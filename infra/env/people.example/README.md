# People of a stage (template)

Copy this directory to `infra/env/<stage>/people/` for a new stage, list the
operators, and commit it. Infra/access reads it (`make access-plan
STAGE=<stage>`); the format and the rules are in
[infra/README.md](../../README.md#people-who-may-do-what) and at the top of
[infra/access/people.tf](../../access/people.tf).
