# Example ruleset — account-status rule. #account firehose events carry
# $.account.status ('takendown' | 'suspended' | 'deactivated' | null).
#
# This is the ruleset's single deliberately-unwired rule: the rule
# evaluates on every account event and its outcome is recorded in the
# ClickHouse execution results (field extraction: AccountEventStatus),
# but it intentionally emits no label effect.

Import(
  rules=[
    'models/base.sml',
  ],
)

# SIGNAL-ONLY: account-status field extraction — evaluated for ClickHouse signal (AccountEventStatus column); deliberately unwired (no effects) so takedown capture stays queryable without labeling.
AccountStatusSignalRule = Rule(
  when_all=[
    AccountEventStatus != None,
  ],
  description=f'Account status event for {UserId}',
)
