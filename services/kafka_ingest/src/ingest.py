import json
import logging
import os

from fastapi import FastAPI
from kafka import KafkaProducer

app = FastAPI()


def split_brokers(raw):
    return [b.strip() for b in raw.split(",") if b.strip()]


def kafka_bootstrap_servers():
    configured = split_brokers(os.environ.get("KAFKA_BROKER", ""))
    return configured or split_brokers("{{ KAFKA_BROKER }}")


def create_producer():
    return KafkaProducer(
        bootstrap_servers=kafka_bootstrap_servers(),
        value_serializer=lambda value: json.dumps(value).encode(),
    )


@app.get("/health")
def health_check():
    return {"status": "ok"}


@app.post("/ingest")
def ingest_data(payload: dict):
    producer = create_producer()
    try:
        producer.send("ingest_topic", payload)
        producer.flush()
        logging.info("Data ingested: %s", payload)
    finally:
        producer.close()
    return {"message": "Data ingested"}
