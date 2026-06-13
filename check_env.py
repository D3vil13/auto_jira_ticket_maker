#!/usr/bin/env python3
from dotenv import load_dotenv; load_dotenv()
import os
for k in ['LITELLM_MODEL', 'API_KEY', 'API_BASE', 'OPENAI_API_KEY', 'JIRA_BASE_URL', 'JIRA_PROJECT_KEY']:
    v = os.getenv(k)
    if v:
        print(f'{k}={v[:60]}...')
    else:
        print(f'{k}=(not set)')
