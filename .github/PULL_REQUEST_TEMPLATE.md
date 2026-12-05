## Summary

<!-- Describe what this PR changes and which roadmap milestone or issue it addresses. -->

## Motivation & Context

<!-- Why is this change needed? Reference any issue or review item. -->

## Verification Checklist

- [ ] `env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY python3 -m unittest discover -s tests -p "test_*.py" -v` passed locally
- [ ] `bash -n scripts/*.sh` and `python3 -m compileall -q engine hooks tests scripts` passed
- [ ] Manifest validation (`claude plugin validate .` / `agy plugin validate .`) passes when installed
- [ ] No real secrets, `.env`, private keys, or production DB details included
- [ ] Verification statuses remain honest (missing or partial evidence is reported `unverified`/`partially_verified`, never `verified`)
- [ ] `README.md` and `ROADMAP.md` updated if CLI flags, schemas, or claims changed
