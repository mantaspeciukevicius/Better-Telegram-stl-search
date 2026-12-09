# Progress

- Checked Docker availability and host resource requirements.
- Checked GitHub source trees and live-tested the reported directory endpoints against eight queries. TGDirectory is the enabled external provider.
- Built the metadata store, ranking, discovery, scanner and private bot. Built the Docker image and staged the deployment directory. Verified that a captionless fixture survives recreation across two separate non-root, read-only containers and that TGDirectory works from the Compose network.
- Automated checks cover compact filename matching, captionless extraction, search classification, deduplication, source renames, source exclusion, SQLite reopening, backup integrity, FloodWait persistence, the owner gate, and resuming a multi-page recent scan.
- Completed Telegram browser onboarding and verified that the deployed Compose service became healthy.
- Verified public unjoined supergroup history and document search on @PrintWW. A 50-document sample contained 41 supported filenames, including an STL and captionless attachments. A subsequent three-page index job collected 127 supported filenames, including 6 STL filenames and 108 captionless attachments.
- Independently re-fetched a captionless STL by its original message ID while unjoined, found it in local filename search, checked SQLite backup integrity, and restarted the container during a discovery job. The discovery job resumed from a persisted checkpoint.
- Registered the private Telegram command menu and verified it contains 16 entries, beginning with /help.
- Search now offers Joined, Unjoined, or Both for public sources. Deep search preserves the scope and STL filter, adds targeted per-source document searches, and sends one combined completion message.
- Version 5 adds background inventory with separate historic and recent scans, per-reader membership, explicit private approval, public-only backups, and a 50 GB application storage budget. Synthetic regressions cover scoped search under candidate pressure, empty source refresh, and resuming a paused job.
