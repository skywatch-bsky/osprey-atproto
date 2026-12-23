# Example ruleset — shared pattern constants. `*_patterns.sml` files export
# bare pattern strings and lists for importing files. Label-guard rules also
# live in models/, including models/label_guards.sml.
#

ExamplecoinPattern = r'examplecoin[-\s]?(airdrop|giveaway)'

ExampleImpersonationHandlePattern = r'^(official|support|admin)\.example\.invalid$'
