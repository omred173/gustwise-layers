# Security

Keep secrets, account IDs, and personal contact information out of the repository and build artifacts. Store the deployment token in the `CLOUDFLARE_API_TOKEN` GitHub Actions secret with **Workers Scripts:Edit** only. Store the account identifier in `CLOUDFLARE_ACCOUNT_ID` as a separate GitHub Actions secret.

Store `GITHUB_DISPATCH_TOKEN` only as a Cloudflare Worker secret on `gustwise-layers-cron` and keep it out of version control. Use a fine-grained GitHub personal access token with only **Actions: write** on `omred173/gustwise-layers`.
