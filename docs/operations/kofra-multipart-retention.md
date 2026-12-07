# Incomplete Drive uploads

Drive allows 24 hours from the initial reservation to resume an upload. Its
transfer coordinator aborts expired uploads whose ID it recorded. The Core API
cron lists incomplete uploads in Drive's Kofra prefix and aborts those initiated
36 hours or more before the scheduled tick. It reaches uploads whose initiation
response was lost and accepts an upload that already disappeared as complete.
It uses Kofra's customer S3 interface. [Kofra lists both operations as supported.](https://kofra.app/docs/s3-compatibility)

## Configure the cleanup

In the gated release that enables Drive transfers, use the same endpoint, region,
bucket and object prefix as Drive. Set the Core API variables
`MULTIPART_RETENTION_ENDPOINT`, `MULTIPART_RETENTION_REGION`,
`MULTIPART_RETENTION_BUCKET` and `MULTIPART_RETENTION_PREFIX` (with the trailing
slash). Set `MULTIPART_RETENTION_ACCESS_KEY_ID` and
`MULTIPART_RETENTION_SECRET_ACCESS_KEY` as Worker secrets. Use a Riaklo customer
key authorized to list multipart uploads and abort them in that prefix. Set
`MULTIPART_RETENTION_ENABLED=true` and keep the five-minute Core API trigger.
Account cleanup runs before Kofra requests. Each tick attempts up to 200
aborts and logs when it leaves work for another tick. Investigate backlog or
failures before an upload approaches 48 hours. Failures include a request ID.

## Verify the test site

Use an isolated workers.dev Core Worker and a customer bucket or scoped
`lanes/<key>/` prefix used exclusively for this proof. Set the same five
configuration variables and use credentials scoped to the test resources.
Before the cron runs, list the prefix and record aggregate counts for an old
unfinished upload (with uploaded parts and no Drive reservation), a fresh
unfinished upload and a completed object. After the run, use
`ListMultipartUploads` or `ListParts` to confirm that the old upload disappeared
and that the fresh upload remains. Confirm the completed object is still
readable. A synthetic S3 fixture can age initiation timestamps immediately and
verify the Worker request, age threshold and repeated runs. Use the customer
endpoint for provider confirmation. Abort the remaining synthetic upload,
delete the completed object and sweep the isolated site.
