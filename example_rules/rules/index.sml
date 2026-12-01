# Example ruleset — top-level dispatch. #record events (the AT Protocol
# operation envelope: $.operation.*) are routed per collection; #identity
# and #account firehose events are routed by ActionName. This mirrors how
# a production ruleset separates record events from identity/account events.

Import(
  rules=[
    'models/base.sml',
  ],
)

Require(
  rule='rules/record/index.sml',
  require_if=IsOperation,
)

Require(
  rule='rules/identity/index.sml',
  require_if=ActionName == 'identity',
)

Require(
  rule='rules/account/index.sml',
  require_if=ActionName == 'account',
)
