#!/usr/bin/env python3
"""
hash_password.py — turn a password you choose into the line that goes in secrets.

Run it, type the password twice, and paste the line it prints under
[auth.users] in .streamlit/secrets.toml (locally) or in the Streamlit Cloud
Settings -> Secrets panel (in production).

    python hash_password.py            # asks for the username too
    python hash_password.py supervisor # username given, only asks the password

The password is typed hidden and never reaches the shell history, the
filesystem, or the network — only the hash is printed.

Equivalent one-liner, if you'd rather not use the script:

    python -c "import hashlib,getpass;print(hashlib.sha256(getpass.getpass().encode()).hexdigest())"
"""
import getpass
import hashlib
import sys


def main():
    username = sys.argv[1] if len(sys.argv) > 1 else input("Username: ").strip()
    if not username:
        print("A username is required.")
        sys.exit(1)

    password = getpass.getpass("Password (typing is hidden): ")
    if len(password) < 12:
        # No es un límite técnico, es el consejo que importa: estos hashes son
        # sha256 sin sal, y contra eso lo que protege de verdad es la longitud.
        # Una frase de cuatro o cinco palabras es fácil de recordar y difícil
        # de adivinar; "Verano2024!" no lo es.
        print("\nWARN: That's under 12 characters. Prefer a passphrase of 4-5 words.")
    if password != getpass.getpass("Repeat it: "):
        print("The two passwords don't match — nothing generated.")
        sys.exit(1)

    digest = hashlib.sha256(password.encode("utf-8")).hexdigest()
    print("\nAdd this under [auth.users] in your secrets:\n")
    print(f'{username} = "{digest}"\n')


if __name__ == "__main__":
    main()
