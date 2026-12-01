# Example ruleset — language-detection rule (ACTIVE BY DEFAULT).
#
# Demonstrates: SkywatchDetectLanguage. Unlike the torch scorers and the
# remote Shield scorer there is nothing to stage — the lingua models ship
# inside the wheel pinned by uv.lock — so this rule is live on a default
# public boot. OSPREY_LANG_MIN_CONFIDENCE (default 0.5) gates the returned
# code; the recorded confidence anchor for unambiguous French is 0.899
# (see skywatch_plugins/docs/language-detection.md). Returns the lowercase
# ISO 639-1 code, or None below the confidence threshold (fail-open).
#
# The example effect labels unambiguous French posts — clearly a
# demonstration, not a moderation policy.

Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
    'models/record/post.sml',
  ],
)

PostLanguage: Optional[str] = SkywatchDetectLanguage(
  text=PostText,
  when_all=[IsCreate, PostText != ''],
)

PostLanguageIsFrench = PostLanguage == 'fr'

FrenchPostRule = Rule(
  when_all=[
    IsCreate,
    PostText != '',
    PostLanguageIsFrench,
  ],
  description=f'Post by {Handle} detected as French: "{PostText}"',
)

WhenRules(
  rules_any=[FrenchPostRule],
  then=[
    AtprotoLabel(
      entity=AtUri,
      cid=Cid,
      label='example-french',
      comment=f'Post by {Handle} detected as French (language detection is active by default)',
      expiration_in_hours=None,
    ),
  ],
)
