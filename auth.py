"""
One-time local OAuth2 setup.

Run this BEFORE deploying to Cloud Run:

    python auth.py

It opens a browser for Google sign-in and saves token.json.
Then add token.json's contents as the GMAIL_TOKEN_JSON secret in Cloud Run.
"""

import json
from src.gmail_client import GmailClient

if __name__ == "__main__":
    client = GmailClient()
    client.authenticate()
    email = client.get_user_email()
    print(f"\nAuthenticated as: {email}")
    print("token.json created successfully.\n")
    print("Next step — store it in Secret Manager:")
    print(
        "  gcloud secrets create gmail-token "
        "--data-file=token.json --project=YOUR_PROJECT_ID"
    )
    print("\nOr set it as a plain env var (base64 for safety):")
    token_content = open("token.json").read()
    print(f"  GMAIL_TOKEN_JSON='{json.dumps(json.loads(token_content))}'")
