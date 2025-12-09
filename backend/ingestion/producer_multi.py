import json
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from kafka import KafkaProducer

from backend.config.kafka_config import PRODUCER_CONFIG, TOPICS
from backend.ingestion.openmeteo_client import OpenMeteoClient


def load_sources_config(path: str) -> Dict[str, Any]:
    """Charge la configuration des sources API."""
    if not os.path.exists(path):
        raise FileNotFoundError(f"Config sources introuvable: {path}")
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def validate_payload(payload: dict) -> bool:
    """
    Validation légère du JSON retourné par l'API.
    On vérifie juste la présence des sections clés attendues
    par le normalizer en aval.
    """
    required_top = ["latitude", "longitude", "current", "hourly", "metadata"]
    for field in required_top:
        if field not in payload:
            print(f"⚠️  Champ manquant '{field}' dans le payload")
            return False

    # Champs minimaux dans current
    required_current = [
        "time",
        "temperature_2m",
        "relative_humidity_2m",
        "wind_speed_10m",
        "pressure_msl",
    ]
    for field in required_current:
        if payload["current"].get(field) is None:
            print(f"⚠️  Champ current manquant '{field}'")
            return False

    return True


class SourceRunner:
    """Gère un polling/rate limit par source."""

    def __init__(self, source_cfg: Dict[str, Any]):
        self.name = source_cfg["name"]
        self.type = source_cfg["type"]
        self.latitude = float(source_cfg.get("latitude"))
        self.longitude = float(source_cfg.get("longitude"))
        self.poll_interval = int(source_cfg.get("poll_interval_seconds", 300))
        rate_limit = max(int(source_cfg.get("rate_limit_per_min", 6)), 1)
        self.min_interval = 60.0 / rate_limit
        self.next_allowed = time.time()

        # Pour l'instant on ne supporte que open-meteo
        if self.type != "open-meteo":
            raise ValueError(f"Type de source non supporté: {self.type}")

        self.client = OpenMeteoClient(latitude=self.latitude, longitude=self.longitude)

    def ready(self) -> bool:
        return time.time() >= self.next_allowed

    def fetch(self) -> Optional[dict]:
        payload = self.client.get_current_weather()
        self.next_allowed = time.time() + self.min_interval
        return payload


class MultiSourceWeatherProducer:
    """
    Producteur multi-API.
    - charge la config des sources
    - applique un rate limit simple par source
    - valide le JSON minimal
    - publie dans data.raw.weather avec metadata enrichie (source)
    """

    def __init__(self, config_path: str = "backend/config/api_sources.json"):
        self.sources = []
        cfg = load_sources_config(config_path)
        for source_cfg in cfg.get("sources", []):
            try:
                self.sources.append(SourceRunner(source_cfg))
            except Exception as e:
                print(f"⚠️  Source ignorée ({source_cfg.get('name')}): {e}")

        if not self.sources:
            raise RuntimeError("Aucune source valide n'a été chargée.")

        self.producer = KafkaProducer(**PRODUCER_CONFIG)
        self.topic = TOPICS["raw"]

    def enrich_metadata(self, payload: dict, source: SourceRunner) -> dict:
        payload = dict(payload)
        payload.setdefault("metadata", {})
        payload["metadata"] = {
            **payload["metadata"],
            "source_id": source.name,
            "source_type": source.type,
            "ingested_at": datetime.now(timezone.utc).isoformat(),
        }
        return payload

    def run(self):
        print("🌍 Multi-source Weather Producer démarré")
        print(f"Sources actives: {[s.name for s in self.sources]}")
        print(f"Topic cible: {self.topic}")
        print("-" * 60)

        try:
            while True:
                idle = True
                for source in self.sources:
                    if not source.ready():
                        continue

                    idle = False
                    payload = source.fetch()
                    if not payload:
                        print(f"⚠️  Pas de données pour {source.name}")
                        continue

                    if not validate_payload(payload):
                        print(f"⏭️  Payload invalide pour {source.name}, non publié")
                        continue

                    enriched = self.enrich_metadata(payload, source)
                    key = f"{source.name}:{enriched['metadata'].get('timestamp', '')}"

                    future = self.producer.send(self.topic, key=key, value=enriched)
                    md = future.get(timeout=10)
                    ts = enriched["metadata"].get("timestamp", "")[:19]
                    print(
                        f"✅ [{ts}] {source.name} -> partition={md.partition} "
                        f"offset={md.offset}"
                    )

                if idle:
                    # Si aucune source n'est prête, attendre un peu
                    time.sleep(1)

        except KeyboardInterrupt:
            print("\n⛔ Producer arrêté")
        finally:
            self.producer.close()


def main():
    producer = MultiSourceWeatherProducer()
    producer.run()


if __name__ == "__main__":
    main()

