# Example ruleset — shared pattern constants. Exported bare (no `_` prefix)
# because importing files consume them; per the conventions, shared model
# files export pattern strings and lists only — never Rule() or
# IncrementWindow().
#
# All values are deliberately fictional (example.invalid domains, invented
# tokens) so the exemplar can never match real traffic by accident.

# Fake giveaway-token pattern: matches "examplecoin airdrop",
# "examplecoin-giveaway", "EXAMPLECOIN Airdrop" (RegexMatch applies
# case_insensitive=True at the call site, not in the pattern).
ExamplecoinPattern = r'examplecoin[-\s]?(airdrop|giveaway)'

# Fake impersonation-handle pattern for identity events: handles that claim
# to be "official" example staff ("official.example.invalid",
# "example-support.example.invalid").
ExampleImpersonationHandlePattern = r'^(official|support|admin)\.example\.invalid$'
