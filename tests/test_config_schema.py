"""Deployment config tests check shape/validity, never a particular sizing choice."""
import math
import unittest
from pathlib import Path
import yaml
from strategy.atr_policy import settings


class TestConfigSchema(unittest.TestCase):
    def test_deployment_config_structure(self):
        cfg = yaml.safe_load((Path(__file__).parents[1] / 'config/config.yaml').read_text())
        settings(cfg)
        entry = cfg['strategy']['entry']
        self.assertIsInstance(entry['tiers'], list)
        self.assertTrue(entry['tiers'])
        for tier in entry['tiers']:
            self.assertLess(tier['vxn_min'], tier['vxn_max'])
            self.assertTrue(math.isfinite(tier['otm_pct']))
            for name in ('qty', 'max_sp_qty'):
                self.assertIsInstance(tier[name], int)
                self.assertGreaterEqual(tier[name], 0)
        for name, threshold, qty in [('dip_increase', 'drop_pct', 'increase_qty'),
                                     ('rise_reduction', 'rise_pct', 'reduce_qty')]:
            rule_cfg = entry.get(name, {})
            self.assertIsInstance(rule_cfg.get('enabled', False), bool)
            for rule in rule_cfg.get('rules', []):
                self.assertTrue(math.isfinite(rule[threshold]))
                self.assertGreaterEqual(rule[threshold], 0)
                self.assertIsInstance(rule[qty], int)
                self.assertGreaterEqual(rule[qty], 0)
        interval = entry.get('min_interval_minutes', 5)
        self.assertTrue(math.isfinite(interval))
        self.assertGreaterEqual(interval, 0)
