# Encrypted term lists

One file per contributor, `<github-login>.age`, written by `canopy guard encrypt-terms` and committed in a
pull request. Each is the contributor's terms file encrypted to the repo key in `../recipient.txt`. CI
decrypts them with the Actions secret `GUARD_AGE_KEY` and reports matches by list number only. See
[docs/guard.md](../../docs/guard.md).
