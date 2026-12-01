# Example ruleset — label reads and guards. Mirrors the label flow contract:
# reads consult only the trusted sources configured via
# LABEL_VALUE_SOURCE_DIDS (keep that .env value in sync with labelers.yaml);
# the async runtime binds HasLabel to the Redis-cached local labels service.
#
# HasLabel(labeler=None) matches any trusted source; HasLabel(labeler=DID)
# restricts the read to that trusted source; an untrusted DID returns False
# with a warning.

Import(
  rules=[
    'models/base.sml',
  ],
)

HasExampleBulkFollowingLabel = HasLabel(entity=UserId, label='example-bulk-following')

HasExampleImpersonationLabel = HasLabel(entity=UserId, label='example-impersonation')

# Source-restricted read: only labels issued by the skywatch.blue labeler
# (a trusted source in the shipped .env.example) count here — demonstrates
# the labeler= restriction distinct from the any-trusted-source reads above.
HasSkywatchIssuedExampleImpersonation = HasLabel(
  entity=UserId,
  label='example-impersonation',
  labeler='did:plc:e4elbtctnfqocyfcml6h2lf7',
)

# RuleT wrappers for apply_if= (which takes a single RuleT, not a bool).
NotHasExampleBulkFollowingLabelRule = Rule(
  when_all=[not HasExampleBulkFollowingLabel],
  description=f'User {UserId} does not have example-bulk-following label',
)

NotHasExampleImpersonationLabelRule = Rule(
  when_all=[not HasExampleImpersonationLabel],
  description=f'User {UserId} does not have example-impersonation label',
)
