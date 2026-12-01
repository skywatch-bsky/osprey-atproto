# Example ruleset entry point. The engine loads this file first (it is the
# file the worker's --rules-path points at); everything else is reachable
# from here through the Require chain.

Import(rules=['models/base.sml'])

Require(rule='rules/index.sml')
