"""
Async client for the EBI Proteins variation API.

Returns catalogued variants for a UniProt accession, each tagged with
clinical significance (aggregated from ClinVar, Ensembl, UniProt and
NCI-TCGA) and predictor scores (SIFT/PolyPhen). The caller filters the
returned list down to the exact substitution.

Why this asks for one position rather than the whole entry
----------------------------------------------------------
The whole-entry endpoint returns *every* catalogued variant for a protein.
For TP53 that is 3,662 features and **13.4 MB**, which took ~35s to pull on
the deployed service. There is an in-process cache below, so the cost is
paid once per protein per instance -- but the API scales to zero, so in
practice almost every visitor landed on a cold instance and waited out a
13 MB download before seeing a result. On the flagship demo chip.

Narrowing with `?accession=..&location=..` returns the same features for
that position in about **100 KB**, a ~136x reduction, and the matching in
AnnotationService is unchanged because it filters on begin/wildType/
alternativeSequence exactly as before. Verified to return byte-identical
matches for TP53 P72R, which depends on receiving *both* of the genomic
variants that produce that substitution -- see `_pick_significance`.

Note on AlphaMissense: it is deliberately NOT sourced here. No free
per-variant REST endpoint exposes AlphaMissense; it ships only as a ~1GB
bulk dataset. `VariantPrediction` is generic so an AlphaMissense provider
can be added later without touching this contract.
"""

import httpx

from config import get_settings

# Module-level cache shared across requests in the long-lived API process.
# Keyed by (accession, position): a position-scoped response is small, so many
# more fit than the old whole-entry payloads did. Simple FIFO eviction keeps
# memory bounded. This only ever helps a warm instance -- the real fix for the
# cold case was shrinking the payload, not caching it harder.
_VARIANT_CACHE: dict[tuple[str, int | None], list[dict]] = {}
_CACHE_MAX = 512


def _features(payload: object) -> list[dict]:
    """
    Pull the feature list out of either response shape.

    The whole-entry endpoint returns one object with "features". The filtered
    query returns a list of matching entries, each with its own "features".
    """
    if isinstance(payload, list):
        return [f for entry in payload for f in (entry.get("features") or [])]
    if isinstance(payload, dict):
        return payload.get("features") or []
    return []


class AnnotationClient:
    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._settings = get_settings()
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=self._settings.http_timeout_seconds,
            follow_redirects=True,
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def fetch_variants(
        self, uniprot_accession: str, position: int | None = None
    ) -> list[dict]:
        """
        Variant features for an accession ([] if none).

        With `position`, asks EBI for just that residue, which is the whole
        point -- see the module docstring. Without it, falls back to the full
        entry, so existing callers keep working.
        """
        key = (uniprot_accession, position)
        cached = _VARIANT_CACHE.get(key)
        if cached is not None:
            return cached

        base = self._settings.proteins_api_base
        if position is None:
            url = f"{base}/variation/{uniprot_accession}"
            params = None
        else:
            url = f"{base}/variation"
            params = {"accession": uniprot_accession, "location": str(position)}

        response = await self._client.get(
            url, params=params, headers={"Accept": "application/json"}
        )
        # 400 = malformed accession, 404 = valid but unknown. Either way there
        # are simply no variants to annotate with.
        if response.status_code in (400, 404):
            features: list[dict] = []
        else:
            response.raise_for_status()
            features = _features(response.json())

        if len(_VARIANT_CACHE) >= _CACHE_MAX:
            _VARIANT_CACHE.pop(next(iter(_VARIANT_CACHE)))  # evict oldest
        _VARIANT_CACHE[key] = features
        return features
