# GitHub for NVDA
# Copyright (C) 2025-2026 Mahadeesh and contributors
# This file is covered by the GNU General Public License, version 2.

"""Public key encryption for feedback, with only what NVDA's Python always has.

RSA-2048 with OAEP (SHA-256) protects two fresh keys; SHA-256 in counter mode encrypts the text and
HMAC-SHA-256 detects any change. Anyone can seal with the public key; only the private key opens."""

import base64
import hashlib
import json
import os
import random

_random = random.SystemRandom()
E = 65537
SIZE = 256  # bytes in a 2048 bit number


def _probably_prime(n):
	for p in (3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37, 41, 43, 47):
		if n % p == 0:
			return False
	d, r = n - 1, 0
	while not d & 1:
		d, r = d >> 1, r + 1
	for _round in range(40):
		x = pow(_random.randrange(2, n - 1), d, n)
		if x in (1, n - 1):
			continue
		for _step in range(r - 1):
			x = x * x % n
			if x == n - 1:
				break
		else:
			return False
	return True


def _prime():
	while True:
		n = _random.getrandbits(1024) | (3 << 1022) | 1
		if n % E != 1 and _probably_prime(n):
			return n


def new_key():
	"""Returns {"n": hex, "d": hex}. "n" is the public part; "d" must stay on this computer."""
	p, q = _prime(), _prime()
	while p == q:
		q = _prime()
	return {"n": format(p * q, "x"), "d": format(pow(E, -1, (p - 1) * (q - 1)), "x")}


def _hash(data):
	return hashlib.sha256(data).digest()


def _stream(key, length):
	return b"".join(_hash(key + i.to_bytes(4, "big")) for i in range((length + 31) // 32))[:length]


def _xor(a, b):
	return bytes(x ^ y for x, y in zip(a, b))


def _mac(key, data):
	key = key.ljust(64, b"\0")
	return _hash(bytes(x ^ 0x5c for x in key) + _hash(bytes(x ^ 0x36 for x in key) + data))


def seal(public_n, value):
	"""Encrypt a JSON value for the owner of the public key. Returns text."""
	plain = json.dumps(value, ensure_ascii=False).encode("utf-8")
	keys, seed = os.urandom(64), os.urandom(32)
	block = _hash(b"") + b"\0" * (SIZE - len(keys) - 2 * 32 - 2) + b"\1" + keys
	block = _xor(block, _stream(seed, len(block)))
	padded = b"\0" + _xor(seed, _stream(block, 32)) + block
	wrapped = pow(int.from_bytes(padded, "big"), E, int(public_n, 16)).to_bytes(SIZE, "big")
	body = _xor(plain, _stream(keys[:32], len(plain)))
	return base64.b64encode(wrapped + body + _mac(keys[32:], wrapped + body)).decode("ascii")


def unseal(key, text):
	"""The value that was sealed. Raises ValueError if it was not sealed for this key or was changed."""
	raw = base64.b64decode("".join(str(text).split()), validate=True)
	if len(raw) < SIZE + 32:
		raise ValueError("too short")
	wrapped, body, tag = raw[:SIZE], raw[SIZE:-32], raw[-32:]
	number = pow(int.from_bytes(wrapped, "big"), int(key["d"], 16), int(key["n"], 16))
	padded = number.to_bytes(SIZE, "big")
	block = padded[33:]
	seed = _xor(padded[1:33], _stream(block, 32))
	block = _xor(block, _stream(seed, len(block)))
	keys = block[-64:]
	if padded[0] or block[:32] != _hash(b"") or _mac(keys[32:], wrapped + body) != tag:
		raise ValueError("cannot open")
	return json.loads(_xor(body, _stream(keys[:32], len(body))).decode("utf-8"))
