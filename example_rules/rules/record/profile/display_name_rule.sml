Import(
  rules=[
    'models/base.sml',
    'models/label_guards.sml',
    'models/record/base.sml',
    'models/record/profile.sml',
  ],
)

ImpersonationTermProfileRule = Rule(
  when_all=[
    IsCreate or IsUpdate,
    HasSkywatchIssuedExampleImpersonation,
    CensorizedListContains(
      list='example_impersonation_terms',
      plurals=True,
      phrases=[ProfileDisplayNameCleaned],
    ) != None,
  ],
  description=f'Impersonation term in display name of {Handle}: "{ProfileDisplayName}"',
)

WhenRules(
  rules_any=[ImpersonationTermProfileRule],
  then=[
    AtprotoLabel(
      entity=UserId,
      label='example-profile-list-match',
      comment=f'Impersonation term in display name of {Handle} (profile update), gated on a skywatch.blue-issued example-impersonation label',
      expiration_in_hours=168,
    ),
  ],
)
