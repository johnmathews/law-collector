"""`python -m lawc.webhooks keygen`: print a new webhook signing key pair.

The private half goes into LAWC_WEBHOOK_SIGNING_KEY (in the secret store, never in git);
the public half is what every watch shows its client. Nothing else is printed or kept.
"""

import sys

from lawc.webhooks.signing import SigningKey

USAGE = "usage: python -m lawc.webhooks keygen  (prints a new webhook signing key pair)"


def main(argv: list[str]) -> int:
    if argv != ["keygen"]:
        print(USAGE, file=sys.stderr)
        return 2
    key = SigningKey.generate()
    print(f"LAWC_WEBHOOK_SIGNING_KEY={key.secret}")
    print(f"public_key={key.public_key}")
    print(
        "Keep LAWC_WEBHOOK_SIGNING_KEY secret; clients verify with the public key.",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
