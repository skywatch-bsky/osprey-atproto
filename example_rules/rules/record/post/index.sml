# Example ruleset — post rules.

Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
    'models/record/post.sml',
  ],
)

Require(rule='rules/record/post/pattern_rule.sml')
Require(rule='rules/record/post/velocity_rule.sml')
Require(rule='rules/record/post/lang_detect_rule.sml')
Require(rule='rules/record/post/hate_score_rule.sml')
Require(rule='rules/record/post/shield_rule.sml')
Require(rule='rules/record/post/jev_classifier_rule.sml')
