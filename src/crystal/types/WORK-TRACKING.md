# Work-tracking types

A generic pack of types that runs any collection the way Jira runs a project: typed work items, append-only comments, field history, links, workflows and automation. Every type here is a builtin (`application/<name>/type.json` in this folder). Mantle checks each write against the fields and edges a type declares, and a child type keeps every field its parent declares.

Roles, teams and people are the collection's own data; no type names one.

A work item's number comes from the number provider (`application/vnd.agience.number-provider+json`) that its collection links to by a `numbered_by` edge.

## application/vnd.agience.work-item+json

A unit of tracked work in a collection: an issue. Its kind is one of its child types; its number comes from the collection's numbered_by number provider and does not change.

Jira equivalent: Issue. Inherits application/json.

| Field | Rule | Jira equivalent |
|---|---|---|
| number | int; does not change; set on create from the numbered_by provider | Issue number |
| key | text; does not change | Issue key (PROJ-123) |
| title | text; required | Summary |
| kind | enum; one of epic, story, task, bug, subtask; required | Issue type |
| state | text; required | Status |
| role | text | Team / component |
| priority | enum; one of P0, P1, P2, P3 | Priority |
| reporter | text; does not change | Reporter |
| labels | list | Labels |
| ref | text | External link / branch |
| resolution | text | Resolution |
| assignee | text | Assignee |

| Edge | Points to |
|---|---|
| blocks | application/vnd.agience.work-item+json |
| waits-on | application/vnd.agience.work-item+json |
| duplicates | application/vnd.agience.work-item+json |
| parent | application/vnd.agience.work-item+json |
| in-epic | application/vnd.agience.work-item.epic+json |
| checks | application/vnd.agience.work-item+json |
| causes | application/vnd.agience.work-item+json |
| relates | application/vnd.agience.work-item+json |
| fixed-in | any artifact |
| shipped-in | any artifact |

## application/vnd.agience.work-item.epic+json

A large body of work that stories, tasks and bugs sit in by an in-epic edge.

Jira equivalent: Epic. Inherits application/vnd.agience.work-item+json.

| Field | Rule | Jira equivalent |
|---|---|---|
| kind | enum; one of epic; required | Issue type = Epic |

## application/vnd.agience.work-item.story+json

Work told from its user's side: who wants what, and why.

Jira equivalent: Story. Inherits application/vnd.agience.work-item+json.

| Field | Rule | Jira equivalent |
|---|---|---|
| kind | enum; one of story; required | Issue type = Story |

## application/vnd.agience.work-item.task+json

A piece of work to do.

Jira equivalent: Task. Inherits application/vnd.agience.work-item+json.

| Field | Rule | Jira equivalent |
|---|---|---|
| kind | enum; one of task; required | Issue type = Task |

## application/vnd.agience.work-item.bug+json

Something that does not work as it should. It says how to reproduce it, what was expected, what happened and where.

Jira equivalent: Bug. Inherits application/vnd.agience.work-item+json.

| Field | Rule | Jira equivalent |
|---|---|---|
| kind | enum; one of bug; required | Issue type = Bug |
| steps | text; required | Steps to reproduce |
| expected | text; required | Expected result |
| actual | text; required | Actual result |
| where | text; required | Environment / affects version |

## application/vnd.agience.work-item.subtask+json

A piece of a larger work item. It names its parent, and links to it by a parent edge.

Jira equivalent: Sub-task. Inherits application/vnd.agience.work-item+json.

| Field | Rule | Jira equivalent |
|---|---|---|
| kind | enum; one of subtask; required | Issue type = Sub-task |
| parent | reference; required | Parent issue |

## application/vnd.agience.comment+json

A comment on a work item, linked to it by an on edge. Comments are append-only: once written, a comment does not change; a correction is a new comment.

Jira equivalent: Comment. Inherits application/json.

| Field | Rule | Jira equivalent |
|---|---|---|
| body | text; required; does not change | Comment body |
| author | text; required; does not change | Comment author |
| created | text; required; does not change | Comment created date |

| Edge | Points to |
|---|---|
| on | application/vnd.agience.work-item+json |
| answers | application/vnd.agience.comment+json |
| corrects | application/vnd.agience.comment+json |

## application/vnd.agience.comment.progress+json

What was done since the last note.

Jira equivalent: Comment. Inherits application/vnd.agience.comment+json.

| Field | Rule | Jira equivalent |
|---|---|---|
| done | text; required; does not change | Work log comment |

## application/vnd.agience.comment.handoff+json

Work passed to another role, with what is next.

Jira equivalent: Comment. Inherits application/vnd.agience.comment+json.

| Field | Rule | Jira equivalent |
|---|---|---|
| to | text; required; does not change | Assignee change |
| next | text; required; does not change | Comment on reassignment |

## application/vnd.agience.comment.blocker+json

What the work waits on.

Jira equivalent: Comment. Inherits application/vnd.agience.comment+json.

| Field | Rule | Jira equivalent |
|---|---|---|
| blocked_on | text; required; does not change | Flagged / impediment |

## application/vnd.agience.comment.question+json

A question the work needs answered, and whom it is for.

Jira equivalent: Comment. Inherits application/vnd.agience.comment+json.

| Field | Rule | Jira equivalent |
|---|---|---|
| ask | text; required; does not change | Comment |
| for | text; does not change | Mention |

## application/vnd.agience.comment.answer+json

The answer to a question comment, linked to it by an answers edge.

Jira equivalent: Comment. Inherits application/vnd.agience.comment+json.

| Field | Rule | Jira equivalent |
|---|---|---|
| answers | reference; required; does not change | Reply |

## application/vnd.agience.comment.decision+json

A decision taken, and who took it.

Jira equivalent: Comment. Inherits application/vnd.agience.comment+json.

| Field | Rule | Jira equivalent |
|---|---|---|
| decided | text; required; does not change | Comment |
| by | text; required; does not change | Approver |

## application/vnd.agience.comment.check+json

A check made on the work and its outcome.

Jira equivalent: Comment. Inherits application/vnd.agience.comment+json.

| Field | Rule | Jira equivalent |
|---|---|---|
| check | text; required; does not change | Review / QA step |
| outcome | enum; one of pass, fail; required; does not change | Review result |

## application/vnd.agience.comment.run+json

A command or job run for the work and how it ended.

Jira equivalent: Comment. Inherits application/vnd.agience.comment+json.

| Field | Rule | Jira equivalent |
|---|---|---|
| command | text; required; does not change | Build / deployment |
| outcome | enum; one of pass, fail, error; required; does not change | Build status |

## application/vnd.agience.comment.system+json

A note the platform writes itself.

Jira equivalent: Comment. Inherits application/vnd.agience.comment+json.

| Field | Rule | Jira equivalent |
|---|---|---|
| event | text; required; does not change | Automation comment |

## application/vnd.agience.comment.resolution+json

How the work was closed.

Jira equivalent: Comment. Inherits application/vnd.agience.comment+json.

| Field | Rule | Jira equivalent |
|---|---|---|
| resolution | text; required; does not change | Resolution |

## application/vnd.agience.comment.correction+json

A correction of an earlier comment, linked to it by a corrects edge.

Jira equivalent: Comment. Inherits application/vnd.agience.comment+json.

| Field | Rule | Jira equivalent |
|---|---|---|
| corrects | reference; required; does not change | Comment edit |

## application/vnd.agience.change+json

One change to one field of a work item, linked to it by an on edge: the item's history. A change does not change.

Jira equivalent: Change history entry. Inherits application/json.

| Field | Rule | Jira equivalent |
|---|---|---|
| field | text; required; does not change | Field |
| from | any; does not change | From |
| to | any; does not change | To |
| author | text; required; does not change | Changed by |
| at | text; required; does not change | Changed at |
| cause | text; does not change | Change source (user / automation) |

| Edge | Points to |
|---|---|
| on | application/vnd.agience.work-item+json |

## application/vnd.agience.workflow+json

The statuses work items move through and the transitions between them. Each status names its category (todo, in-progress or done). Each transition names from, to, and its conditions, validators, required fields and post-functions.

Jira equivalent: Workflow. Inherits application/json.

| Field | Rule | Jira equivalent |
|---|---|---|
| statuses | list; required | Statuses and status categories |
| transitions | list; required | Transitions (conditions, validators, screens, post-functions) |

| Edge | Points to |
|---|---|
| governs | any artifact |

## application/vnd.agience.rule+json

An automation rule: when its trigger fires and its conditions hold, it takes its actions.

Jira equivalent: Automation rule. Inherits application/json.

| Field | Rule | Jira equivalent |
|---|---|---|
| trigger | text; required | Trigger |
| conditions | list | Conditions |
| actions | list; required | Actions |

| Edge | Points to |
|---|---|
| governs | any artifact |

## application/vnd.agience.rule-run+json

One run of an automation rule: its audit log entry. A run does not change.

Jira equivalent: Automation audit log entry. Inherits application/json.

| Field | Rule | Jira equivalent |
|---|---|---|
| rule | reference; required; does not change | Rule |
| at | text; required; does not change | Run time |
| outcome | enum; one of done, skipped, failed; required; does not change | Status |
| detail | text; does not change | Details |

| Edge | Points to |
|---|---|
| of | application/vnd.agience.rule+json |
| on | application/vnd.agience.work-item+json |

## Links

A work item links to another by one of these edges. Each has an outward name, read from the source, and an inward name, read from the target (the work item's `links` block).

| Edge | Outward | Inward | Points to | Jira equivalent |
|---|---|---|---|---|
| blocks | blocks | is blocked by | application/vnd.agience.work-item+json | Blocks |
| waits-on | waits on | is waited on by | application/vnd.agience.work-item+json | Depends on |
| duplicates | duplicates | is duplicated by | application/vnd.agience.work-item+json | Duplicates |
| parent | is a subtask of | has subtask | application/vnd.agience.work-item+json | Parent / sub-task |
| in-epic | is in epic | holds | application/vnd.agience.work-item.epic+json | Epic link |
| checks | checks | is checked by | application/vnd.agience.work-item+json | Tests |
| causes | causes | is caused by | application/vnd.agience.work-item+json | Causes |
| relates | relates to | relates to | application/vnd.agience.work-item+json | Relates |
| fixed-in | is fixed in | fixes | any artifact | Fix version |
| shipped-in | shipped in | ships | any artifact | Release |

## Not in the pack

Sprints, story points, due dates and time tracking.
