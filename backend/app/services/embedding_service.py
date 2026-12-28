import os
import requests

# Primary and router HuggingFace Inference API endpoints for bge-base-en-v1.5
HF_API_URL = "https://api-inference.huggingface.co/pipeline/feature-extraction/BAAI/bge-base-en-v1.5"
HF_ROUTER_URL = "https://router.huggingface.co/hf-inference/models/BAAI/bge-base-en-v1.5/pipeline/feature-extraction"
HF_TOKEN = os.getenv("HF_TOKEN")  # Optional: Add a HuggingFace token to .env to avoid rate limits


def _normalize_embedding_payload(payload) -> list[float]:
    if isinstance(payload, list) and payload:
        if isinstance(payload[0], list):
            return [float(x) for x in payload[0]]
        if isinstance(payload[0], (int, float)):
            return [float(x) for x in payload]
    return []


def generate_embedding(
    text: str,
    is_query: bool = False
) -> list[float]:
    """
    Generate embeddings using the HuggingFace Inference API instead of local PyTorch.
    Falls back to the HF router endpoint if the legacy endpoint returns 404/410.
    """
    if is_query:
        text = (
            "Represent this sentence for searching "
            "relevant passages: " + text
        )

    headers = {}
    token = HF_TOKEN or os.getenv("HF_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"

    for url in (HF_API_URL, HF_ROUTER_URL):
        try:
            response = requests.post(
                url,
                headers=headers,
                json={"inputs": text},
                timeout=10,
            )
            if response.status_code == 200:
                embedding = _normalize_embedding_payload(response.json())
                if embedding:
                    return embedding
            elif response.status_code in (404, 410):
                continue
            else:
                print(f"Error generating embedding ({response.status_code}): {response.text}")
                return []
        except requests.RequestException as exc:
            print(f"Embedding request error on {url}: {exc}")
            continue

    return []
