Import(
  rules=[
    'models/base.sml',
  ],
)

HasExampleBulkFollowingLabel = HasLabel(entity=UserId, label='example-bulk-following')

HasExampleImpersonationLabel = HasLabel(entity=UserId, label='example-impersonation')

HasSkywatchIssuedExampleImpersonation = HasLabel(
  entity=UserId,
  label='example-impersonation',
  labeler='did:plc:e4elbtctnfqocyfcml6h2lf7',
)

NotHasExampleBulkFollowingLabelRule = Rule(
  when_all=[not HasExampleBulkFollowingLabel],
  description=f'User {UserId} does not have example-bulk-following label',
)

NotHasExampleImpersonationLabelRule = Rule(
  when_all=[not HasExampleImpersonationLabel],
  description=f'User {UserId} does not have example-impersonation label',
)
