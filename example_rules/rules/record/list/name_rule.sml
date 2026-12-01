# Example ruleset — list name rule (light exemplar for
# app.bsky.graph.list). CensorizedListContains over the cleaned list name,
# demonstrating list-backed matching on a non-post record type.

Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
    'models/record/list.sml',
  ],
)

SpamTermListNameRule = Rule(
  when_all=[
    IsCreate or IsUpdate,
    ListName != '',
    CensorizedListContains(
      list='example_spam_terms',
      plurals=True,
      phrases=[ListNameCleaned],
    ) != None,
  ],
  description=f'Spam term in list name created by {Handle}: "{ListName}"',
)

WhenRules(
  rules_any=[SpamTermListNameRule],
  then=[
    AtprotoLabel(
      entity=AtUri,
      cid=Cid,
      label='example-list-name-match',
      comment=f'Spam term found in list name by {Handle}: "{ListName}"',
      expiration_in_hours=168,
    ),
  ],
)
