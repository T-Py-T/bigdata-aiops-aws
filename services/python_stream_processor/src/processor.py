import json
import logging
import os

from kafka import KafkaConsumer


def split_brokers(raw):
    return [b.strip() for b in raw.split(",") if b.strip()]


def kafka_bootstrap_servers():
    configured = split_brokers(os.environ.get("KAFKA_BROKER", ""))
    return configured or split_brokers("{{ KAFKA_BROKER }}")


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
