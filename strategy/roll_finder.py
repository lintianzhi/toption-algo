import logging
import math
import asyncio
from datetime import datetime, timedelta

class RollFinder:
    def __init__(self, data_feed, config):
        self.feed = data_feed
        self.config = config
        self.logger = logging.getLogger(__name__)

    async def find_best_roll(self, current_contract, current_price, target_credit=None, exclude_con_ids=None):
        async with self.feed.market_data.scope() as lease:
            async with self.feed.market_data.scope() as candidate_lease:
                return await self._find_best_roll(lease, candidate_lease, current_contract, current_price, target_credit, exclude_con_ids)

    async def _find_best_roll(self, lease, candidate_lease, current_contract, current_price, target_credit=None, exclude_con_ids=None):
        """
        Finds the best contract to roll into using MID prices for comparison.
        Uses target_credit as the minimum net credit filter (positive=credit required, negative=loss tolerated).
        Supports excluding previously failed contracts via exclude_con_ids.
        Returns a result dict with full diagnostic info.
        """
        if exclude_con_ids is None:
            exclude_con_ids = set()

        result = {
            'candidate': None,
            'close_cost': None,
            'close_bid': None,
            'close_ask': None,
            'min_credit': 0.0,
            'spot': current_price,
            'checked': [],
            'diagnostics': [],
            'dates_scanned': 0,
            'error': None,
        }

        # 1. Get cost to close current position
        ticker = await lease.get(current_contract)
        start_time = datetime.now()
        while not (math.isfinite(ticker.bid) and math.isfinite(ticker.ask) and 0 < ticker.bid <= ticker.ask):
            if (datetime.now() - start_time).seconds > 5:
                self.logger.warning(f"Timeout waiting for price on {current_contract.localSymbol}")
                result['error'] = 'Timeout getting close cost (5s)'
                return result
            await asyncio.sleep(0.1)
        
        close_ask = ticker.ask
        close_bid = ticker.bid
        close_mid = round((close_bid + close_ask) / 2, 2)
        
        if close_mid <= 0:
            self.logger.warning(f"Invalid close cost for {current_contract.localSymbol}: mid={close_mid}")
            result['error'] = f'Invalid close cost: bid={close_bid} ask={close_ask}'
            return result

        if target_credit is None:
            target_credit = self.config['strategy'].get('roll', {}).get('target_credit', 0.0)
        effective_min_credit = target_credit
        
        result['close_cost'] = close_mid
        result['close_bid'] = close_bid
        result['close_ask'] = close_ask
        result['min_credit'] = effective_min_credit
        
        self.logger.info(f"Looking for Roll. Close Mid: {close_mid} (Bid:{close_bid}/Ask:{close_ask}). Target Credit Threshold: {effective_min_credit:.2f}")

        # 2. Iterate through future expirations
        try:
            current_expiry = datetime.strptime(current_contract.lastTradeDateOrContractMonth, '%Y%m%d')
        except ValueError:
             self.logger.error(f"Invalid expiry format: {current_contract.lastTradeDateOrContractMonth}")
             result['error'] = f'Invalid expiry: {current_contract.lastTradeDateOrContractMonth}'
             return result

        max_days = self.config['strategy']['roll']['max_days_out']
        
        today = datetime.now().date()
        
        start_date = max(today + timedelta(days=1), current_expiry.date() + timedelta(days=1))
        end_date = today + timedelta(days=max_days)
        
        days_to_scan = (end_date - start_date).days
        
        if days_to_scan <= 0:
            self.logger.warning(f"Roll window exhausted. Current expiry {current_expiry.date()} is beyond max horizon {end_date}.")
            result['error'] = f'Search window exhausted ({current_expiry.date()} beyond {end_date})'
            return result
        
        max_itm_pct = self.config['strategy']['roll'].get('max_itm_pct', 0.0)
        trading_class = current_contract.tradingClass
        if not trading_class:
            result['error'] = 'Unknown trading class of held option; do not force-close'
            return result
        found_matching_chain = False
        
        # Scan loop
        for i in range(days_to_scan + 1):
            target_date = start_date + timedelta(days=i)
            
            if target_date.weekday() >= 5:
                continue
                
            target_str = target_date.strftime('%Y%m%d')
            result['dates_scanned'] += 1
            
            from ib_insync import Option
            wildcard = Option(self.feed.underlying_symbol, target_str, 0, 'P', self.config['symbol']['exchange'],
                              tradingClass=trading_class)
            details = await self.feed.ib.reqContractDetailsAsync(wildcard)
            
            date_label = f"{target_str[4:6]}/{target_str[6:8]}"
            if not details:
                result['diagnostics'].append(f"┌ {date_label}: ⚠️ 该日期无可用的有效到期链 (查无对应合约或未交易)")
                continue
                
            max_allowed_strike = current_price * (1 + max_itm_pct)
            
            # Some expiries have multiple option classes for the same underlying.
            # Filter before sorting/limiting so an unrelated strike cannot use
            # a quote slot or count as missing data for the held class.
            chain = [d.contract for d in details if d.contract.tradingClass == trading_class]
            if not chain:
                result['diagnostics'].append(f'┌ {date_label}: no listed {trading_class} puts')
                continue
            found_matching_chain = True
            daily_candidates = []
            for c in chain:
                if c.strike <= max_allowed_strike and c.strike > current_price * 0.8:
                    daily_candidates.append(c)
            
            if not daily_candidates:
                result['diagnostics'].append(f"┌ {date_label}: 共拉取 {len(details)} 个期权但全超出可滚动行权范围 [需 {current_price * 0.8:.1f} ~ {max_allowed_strike:.1f}]")
                continue

            daily_candidates.sort(key=lambda x: x.strike, reverse=True)
            
            for cand in daily_candidates[:10]:
                cand.exchange = self.config['symbol']['exchange']
                
                is_excluded = (cand.conId and cand.conId in exclude_con_ids) or cand.localSymbol in exclude_con_ids
                if is_excluded:
                    # Already attempted and confirmed cancelled: its quote can
                    # neither qualify it again nor make the scan incomplete.
                    result['checked'].append(dict(symbol=cand.localSymbol, expiry=target_str,
                        strike=cand.strike, bid=None, ask=None, mid=None, net_credit=None, status='EXCLUDED'))
                    continue
                
                cand_ticker = await candidate_lease.get(cand)
                
                w_start = datetime.now()
                while not (math.isfinite(cand_ticker.bid) and math.isfinite(cand_ticker.ask) and 0 < cand_ticker.bid <= cand_ticker.ask):
                        if (datetime.now() - w_start).seconds > 3:
                            break
                        await asyncio.sleep(0.1)
                
                cand_bid = cand_ticker.bid if cand_ticker.bid == cand_ticker.bid and cand_ticker.bid > 0 else None
                cand_ask = cand_ticker.ask if cand_ticker.ask == cand_ticker.ask and cand_ticker.ask > 0 else None
                
                candidate_lease.release()

                entry = {
                    'symbol': cand.localSymbol,
                    'expiry': target_str,
                    'strike': cand.strike,
                    'bid': cand_bid,
                    'ask': cand_ask,
                    'mid': None,
                    'net_credit': None,
                    'status': 'NO_DATA',
                }
                
                # Refresh the close leg too: a multi-expiry scan can be lengthy.
                if not (math.isfinite(ticker.bid) and math.isfinite(ticker.ask) and 0 < ticker.bid <= ticker.ask):
                    result['error'] = 'Close quote expired during roll search'
                    return result
                close_mid = round((ticker.bid + ticker.ask) / 2, 2)
                result.update(close_bid=ticker.bid, close_ask=ticker.ask, close_cost=close_mid)
                # Calculate mid price only with a complete, non-crossed quote.
                if cand_bid is not None and cand_ask is not None and cand_bid <= cand_ask:
                    if cand_ask is not None:
                        entry['mid'] = round((cand_bid + cand_ask) / 2, 2)
                    else:
                        entry['mid'] = cand_bid  # fallback to bid if ask unavailable
                    
                    net_credit = entry['mid'] - close_mid
                    entry['net_credit'] = round(net_credit, 2)
                    
                    if net_credit >= effective_min_credit:
                        entry['status'] = 'SELECTED'
                        result['checked'].append(entry)
                        result['candidate'] = cand
                        self.logger.info(f"Found Roll Candidate: {cand.localSymbol} (Mid: {entry['mid']}, Credit: {net_credit:.2f})")
                        return result
                    else:
                        entry['status'] = 'REJECTED'
                
                result['checked'].append(entry)
        
        if not found_matching_chain:
            result['error'] = f'No confirmed option chain for {trading_class}; do not force-close'
        elif any(item['status'] == 'NO_DATA' for item in result['checked']):
            result['error'] = 'Incomplete candidate market data; do not force-close'
        self.logger.warning("No suitable roll candidate found.")
        return result

    @staticmethod
    def format_skip(result, source_symbol, max_examples=None):
        """Plain text: retain every bad quote in logs, fewer examples in Telegram."""
        checked = result['checked']
        missing = [item for item in checked if item['status'] == 'NO_DATA']
        rejected = sum(item['status'] == 'REJECTED' for item in checked)
        excluded = sum(item['status'] == 'EXCLUDED' for item in checked)
        lines = [f"Roll skipped: {source_symbol} — {result['error']}",
                 f"Checked {len(checked)} | Invalid quote {len(missing)} | "
                 f"Below credit {result['min_credit']:.2f}: {rejected} | Excluded {excluded}"]
        examples = missing if max_examples is None else missing[:max_examples]
        for item in examples:
            bid, ask = item['bid'], item['ask']
            unavailable = [name for name, value in [('bid', bid), ('ask', ask)] if value is None]
            reason = 'no valid ' + '/'.join(unavailable) if unavailable else 'crossed bid/ask'
            label = item['symbol'] or f"{item['expiry']} {item['strike']:g}P"
            bid_text = 'N/A' if bid is None else f'{bid:.2f}'
            ask_text = 'N/A' if ask is None else f'{ask:.2f}'
            lines.append(f'{label}: bid={bid_text} ask={ask_text} ({reason})')
        if len(examples) < len(missing):
            lines.append(f'+{len(missing) - len(examples)} more in bot.log')
        return '\n'.join(lines)

    @staticmethod
    def compact_report(full_report, result):
        """Keep the header and outcome, replacing the large candidate list."""
        head, marker, rest = full_report.partition('<blockquote expandable>')
        if not marker:
            return full_report
        _, _, outcome = rest.partition('</blockquote>')
        return (f"{head}Checked {len(result['checked'])} candidates. "
                f"Full report: bot.log{outcome}")

    @staticmethod
    def format_report(result, source_symbol):
        """
        Format roll search result as a single HTML message with expandable blockquote.
        Returns (message_text, parse_mode).
        """
        found = result['candidate'] is not None
        icon = '✅' if found else '❌'
        
        lines = [f"🔄 <b>Roll Search: {source_symbol}</b> → {icon}"]
        lines.append("━━━━━━━━━━━━━━━━━━━━")

        if result['error']:
            lines.append(f"⚠️ Error: {result['error']}")
            return '\n'.join(lines), 'HTML'

        # Parameters
        lines.append(f"Spot: ${result['spot']:.2f}")
        close_detail = f"${result['close_cost']:.2f}"
        if result['close_bid'] is not None and result['close_ask'] is not None:
            close_detail += f" ({result['close_bid']:.2f}/{result['close_ask']:.2f})"
        lines.append(f"Close Mid: {close_detail}")
        lines.append(f"Threshold: ≥ ${result['min_credit']:.2f}")
        lines.append(f"Dates: {result['dates_scanned']}  |  Price: Mid")

        checked = result['checked']
        diagnostics = result.get('diagnostics', [])
        if not checked:
            if diagnostics:
                diag_lines = ["⚠️ <b>本次扫描区间未筛出候选期权 (详细排归原因为下)</b>:"]
                for d in diagnostics:
                    diag_lines.append(f"│ {d}")
                blockquote_content = '\n'.join(diag_lines)
                lines.append(f"\n<blockquote expandable>{blockquote_content}</blockquote>")
            else:
                lines.append("\n⚠️ No candidates in strike range")
            return '\n'.join(lines), 'HTML'

        # Build candidate lines grouped by date (inside expandable blockquote)
        cand_lines = [f"📊 <b>Candidates ({len(checked)})</b>:"]
        
        current_date = None
        for entry in checked:
            exp = entry['expiry']
            if exp != current_date:
                current_date = exp
                date_label = f"{exp[4:6]}/{exp[6:8]}"
                cand_lines.append(f"┌ {date_label}:")
            
            strike = f"{entry['strike']:.0f}P"
            if entry['status'] == 'EXCLUDED' and entry['mid'] is None:
                cand_lines.append(f"│ {strike:>6}  🚫 Already attempted")
            elif entry['mid'] is not None:
                credit = entry['net_credit']
                credit_str = f"+{credit:.2f}" if credit >= 0 else f"{credit:.2f}"
                spread = ""
                if entry['bid'] is not None and entry['ask'] is not None:
                    spread = f" ({entry['bid']:.2f}/{entry['ask']:.2f})"
                if entry['status'] == 'SELECTED':
                    cand_lines.append(f"│ {strike:>6}  Mid ${entry['mid']:.2f}{spread} → {credit_str} ✅")
                elif entry['status'] == 'EXCLUDED':
                    cand_lines.append(f"│ {strike:>6}  Mid ${entry['mid']:.2f}{spread} → {credit_str} 🚫 Excluded")
                else:
                    cand_lines.append(f"│ {strike:>6}  Mid ${entry['mid']:.2f}{spread} → {credit_str} ❌")
            else:
                cand_lines.append(f"│ {strike:>6}  ⏳ No Data")

        if diagnostics:
            cand_lines.append("─── 日期过滤与空列表说明 ───")
            for d in diagnostics:
                cand_lines.append(f"│ {d}")

        # Wrap candidates in expandable blockquote
        blockquote_content = '\n'.join(cand_lines)
        lines.append(f"\n<blockquote expandable>{blockquote_content}</blockquote>")

        # Summary
        if found:
            lines.append(f"✅ → <b>{result['candidate'].localSymbol}</b>")
        else:
            valid = [e for e in checked if e['net_credit'] is not None]
            if valid:
                best = max(valid, key=lambda e: e['net_credit'])
                gap = result['min_credit'] - best['net_credit']
                lines.append(f"❌ Best: {best['symbol']}  Credit {best['net_credit']:+.2f}  (差 ${gap:.2f})")
            else:
                lines.append(f"❌ No eligible candidate: {sum(e['status'] == 'EXCLUDED' for e in checked)} excluded, "
                             f"{sum(e['status'] == 'NO_DATA' for e in checked)} without valid quotes")

        return '\n'.join(lines), 'HTML'

