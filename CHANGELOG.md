# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- **Configurable Symbol**: Replaced hardcoded "QQQ" and "VXN" with configuration parameters (`symbol.underlying`, `symbol.volatility_index`) in `config.yaml`.
- **Auto-Sell Assignment**: Added logic to automatically detect and sell assigned stock positions (Long Stock) to close the position immediately.
- **Dynamic Data Feed**: Updated `DataFeed` to initialize contracts based on configuration.
- **Signal Generator Update**: Updated `SignalGenerator` to use configured underlying symbol for position tracking.
- **Roll Logic Update**: Updated `RollFinder` to search option chains for the configured underlying symbol.

### Changed
- Refactored `main.py` to use the new configuration structure.
- Updated `README.md` with new configuration options and features.
- **Scheduling**: Changed trade window configuration from absolute times (e.g., "10:00") to relative offsets (minutes from market open/close). This ensures correct behavior during early closes (e.g., half-days).
