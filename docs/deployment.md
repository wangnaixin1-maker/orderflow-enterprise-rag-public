# Deployment (draft; not yet validated)

No clean installation or full deployment has been performed for this candidate. The project does not yet have a validated complete backend dependency manifest, lock file, example configuration, seed procedure or independent service bootstrap. The existing Compose file starts Redis, Qdrant and a worker; its worker expects a separately reachable MySQL server and model service. Do not run it against existing data.

An eventual isolated setup needs:

1. A fresh Python environment and an audited, complete dependency set; optional OCR packages and model assets must be handled separately.
2. A new isolated MySQL database and restricted database user. Configure the `ORDERFLOW_DB_*` values and a newly generated `ORDERFLOW_JWT_SECRET` through a local secret mechanism. No actual credential belongs in the repository.
3. Isolated Qdrant and Redis instances, with dedicated collections and queues. Set the relevant Qdrant, Redis/Celery and M1 collection configuration explicitly.
4. A compatible isolated generation and embedding service, including reviewed model sources and dimensions. Configure its endpoint explicitly.
5. An isolated document storage root. Apply the complete Alembic migration chain only after checking the target database and making a recovery plan. Migration is **not** validated in this copy.
6. A verified way to provision users and permissions, start the index worker and expose the scoped API. The existing `app.m1_staging:create_app` factory mounts legacy and scoped applications and has additional configuration and lifecycle dependencies. A start command must be confirmed in a clean environment before it is documented as a working recipe.

The optional demo workspace script now requires `ORDERFLOW_DEMO_PASSWORD`; the transformation has not been exercised. Existing Dockerfiles and Compose configuration are candidates for review, not verified deployment assets. This document intentionally omits claims that a one-command installation works.
