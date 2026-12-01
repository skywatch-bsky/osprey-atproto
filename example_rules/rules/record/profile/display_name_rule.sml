# Example ruleset — profile display-name rule.
#
# Demonstrates:
#   - CensorizedListContains, the censorize-aware list UDF, over
#     lists/example_impersonation_terms.yaml (plurals=True), applied to the
#     cleaned display name — the list-backed pattern-matching idiom
#   - a source-restricted label read: HasSkywatchIssuedExampleImpersonation
#     (models/label_guards.sml) counts only labels issued by the
#     skywatch.blue labeler, distinct from the any-trusted-source reads
#     other rules use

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
