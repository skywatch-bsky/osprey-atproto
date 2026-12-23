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
