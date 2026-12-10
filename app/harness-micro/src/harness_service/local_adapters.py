from uuid import uuid4

from .harness_handler import Claim, ClaimDisposition, PayloadConflictError


class InMemoryIdempotencyStore:

    def __init__(self):
        self.records = {}

    async def claim(self, *, key, payload_digest):
        record = self.records.get(key)

        if record is not None:
            if record["digest"] != payload_digest:
                raise PayloadConflictError("Event payload has changed")
            if record["state"] == "published":
                return Claim(ClaimDisposition.PUBLISHED, record["token"])
            if record["state"] == "saved":
                return Claim(ClaimDisposition.SAVED, record["token"], record["event"])

        token = str(uuid4())
        self.records[key] = {"digest": payload_digest, "token": token, "state": "claimed", "event": None}

        return Claim(ClaimDisposition.NEW, token)

    async def save_output(self, *, key, claim_token, output_event):
        record = self.records[key]

        if record["token"] != claim_token:
            raise RuntimeError("Invalid claim token")

        record["event"] = dict(output_event)
        record["state"] = "saved"

    async def mark_published(self, *, key, claim_token):
        record = self.records[key]

        if record["token"] != claim_token:
            raise RuntimeError("Invalid claim token")

        record["state"] = "published"
