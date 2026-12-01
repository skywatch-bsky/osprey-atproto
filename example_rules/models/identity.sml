# Example ruleset — identity-event model. #identity firehose events carry
# the resolved handle at $.identity.handle; record-event fields are absent.

IdentityEventHandle: str = JsonData(
  path='$.identity.handle',
  required=False,
  coerce_type=True,
)
