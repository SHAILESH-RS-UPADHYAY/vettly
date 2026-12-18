# Security

## Reporting a problem

Please don't open a public issue for a security problem. Email shaileshrsupadhyay@gmail.com with what you found and the steps to reproduce it.

## What is in scope

- The live site, https://vettly.80-225-226-224.sslip.io
- The code in this repository

## How the app protects data

- Every data route needs a valid Clerk session token from an allowed site.
- A public server with `HOSTED` set refuses requests when sign-in isn't configured.
- AI keys that users save are encrypted at rest with a server-side secret.
- No secrets are stored in this repository. Settings go in gitignored `.env` files.
