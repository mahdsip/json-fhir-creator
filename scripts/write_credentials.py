"""Reads `aws iam create-access-key` JSON on stdin and appends it as a profile (file mode 600)."""
import json
import os
import sys

key = json.load(sys.stdin)["AccessKey"]
path, profile = sys.argv[1], sys.argv[2]
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
with os.fdopen(fd, "a") as f:
    f.write("\n[" + profile + "]\n")
    f.write("aws_access_key_id = " + key["AccessKeyId"] + "\n")
    f.write("aws_secret_access_key = " + key["SecretAccessKey"] + "\n")
os.chmod(path, 0o600)
print("Perfil [" + profile + "] creado para el usuario " + key["UserName"] + ".")
