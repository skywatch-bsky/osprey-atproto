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
