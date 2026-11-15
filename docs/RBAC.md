# Initial AIButler RBAC Matrix

Authentication establishes a principal. Authorization evaluates the principal's system role, tenant membership, requested action, and tenant scope. Deny by default. A caller-supplied tenant header is never an identity source.

| Resource/action | Platform Administrator | Platform Operator | Model Publisher | Security Auditor | Tenant Owner | Tenant Admin | Model Developer | Application Developer | Billing Viewer | Tenant Viewer |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Manage clusters/system config | Allow | Limited | Deny | Read | Deny | Deny | Deny | Deny | Deny | Deny |
| Manage global model catalog | Allow | Deny | Allow | Read | Read | Read | Read | Read | Read | Read |
| Manage tenant membership/settings | Allow | Deny | Deny | Audit only | Own tenant | Own tenant, no Owner grants | Deny | Deny | Deny | Deny |
| Manage tenant model access/credentials | Allow | Deny | Deny | Audit only | Own tenant | Own tenant | Deny | Own app credentials | Deny | Deny |
| Deploy/update tenant model services | Allow | Operational only | Deny | Audit only | Own tenant | Own tenant | Own tenant | Deny | Deny | Deny |
| Invoke enabled model | Policy admin | Deny | Deny | Deny | Own tenant | Own tenant | Own tenant | Own app | Deny | Deny |
| Read tenant usage/cost | Allow with audited access | Deny by default | Deny | Metadata only | Own tenant | Own tenant | Own service | Own app | Own tenant | Deny |
| Read raw inference payload | Deny by default | Deny | Deny | Deny | Deny by default | Deny by default | Deny by default | Own request only if explicitly retained | Deny | Deny |
| Read platform audit | Allow | Operational events | Catalog events | Allow | Own tenant events | Own tenant events | Own action events | Own action events | Billing events | Deny |

`Limited`, `Operational only`, `Audit only`, and `Own ...` require an explicit resource/action scope in the API implementation. This table is a starting point, not a complete production authorization specification.
