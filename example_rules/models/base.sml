# Example ruleset — base model: the AT Protocol envelope at-kafka emits,
# shared identity/account fields, and the time constants every rule file
# should use (never write 24 * Hour inline).
#
# This file is the style reference for models: EntityJson for identity
# entities, JsonData for record fields, Optional[...] only where a rule
# genuinely distinguishes missing from empty.

ActionName=GetActionName()

UserId: Entity[str] = EntityJson(
  type='UserId',
  path='$.did',
  required=False,
)

Handle: Entity[str] = EntityJson(
  type='Handle',
  path='$.eventMetadata.handle',
  required=False,
)

PdsHost: Entity[str] = EntityJson(
  type='PdsHost',
  path='$.eventMetadata.pdsHost',
  required=False,
)

DisplayName: str = JsonData(
  path='$.eventMetadata.profile.displayName',
  required=False,
  coerce_type=True,
)

Description: str = JsonData(
  path='$.eventMetadata.profile.description',
  required=False,
  coerce_type=True,
)

AccountAgeSeconds: Optional[int] = JsonData(
  path='$.eventMetadata.accountAge',
  required=False,
)

AccountAgeSecondsUnwrapped: int = ResolveOptional(
  optional_value=AccountAgeSeconds,
  default_value=999999999,
)

OperationKind: Optional[str] = JsonData(
  path='$.operation.action',
  required=False,
)

IsOperation = OperationKind != None

# #account firehose events (forwarded by at-kafka). $.account.status is
# 'takendown' | 'suspended' | 'deactivated' | None (= active) and is
# populated only on ActionName == 'account' events.
AccountEventStatus: Optional[str] = JsonData(
  path='$.account.status',
  required=False,
)

Second: int = 1
Minute: int = Second * 60
FiveMinute: int = Minute * 5
TenMinute: int = Minute * 10
ThirtyMinute: int = Minute * 30
Hour: int = Minute * 60
Day: int = Hour * 24
Week: int = Day * 7
