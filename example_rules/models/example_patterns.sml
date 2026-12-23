# Example ruleset — shared pattern constants. Exported bare (no `_` prefix)
# because importing files consume them; per the conventions, shared model
# files export pattern strings and lists only — never Rule() or
# IncrementWindow().
#

ExamplecoinPattern = r'examplecoin[-\s]?(airdrop|giveaway)'

ExampleImpersonationHandlePattern = r'^(official|support|admin)\.example\.invalid$'
