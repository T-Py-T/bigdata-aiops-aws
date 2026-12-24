import json
import logging
import os

from kafka import KafkaConsumer


def kafka_bootstrap_servers():
    raw = os.environ.get("KAFKA_BROKER") or "{{ KAFKA_BROKER }}"
    return [b.strip() for b in raw.split(",") if b.strip()]


def decode_kafka_value(message: bytes):
    return json.loads(message.decode("utf-8"))


def create_consumer():
    return KafkaConsumer(
        "ingest_topic",
        bootstrap_servers=kafka_bootstrap_servers(),
        value_deserializer=decode_kafka_value,
    )


def process_message(message):
    logging.info("Processing message: %s", message)


if __name__ == "__main__":
    for message in create_consumer():
        process_message(message.value)
