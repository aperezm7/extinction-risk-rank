"""FastAPI gateway. The only public entrypoint."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

import pandas as pd
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi import Path as PathParam
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from services.features.transform import species_feature_matrix
from services.gateway.repository import json_float, normalize_name, threatened_flag
from src.cover import greedy_family_cover

DEFAULT_SPECIES_CSV = Path("tests/fixtures/mammals.csv")

# Values Swagger's Try it out box should already contain.
EXAMPLE_SPECIES = "Varecia rubra"
EXAMPLE_ORDER = "Carnivora"
EXAMPLE_N = 20
EXAMPLE_K_WITHIN_N = "order=Carnivora&n=20&k=5"


class SuggestedError(Exception):
    """HTTP error whose body names a real species or order to try next."""

    def __init__(self, status_code: int, detail: str, suggestion: str):
        self.status_code = status_code
        self.detail = detail
        self.suggestion = suggestion


class SuggestedErrorBody(BaseModel):
    detail: str
    suggestion: str = Field(
        description="A real scientific name, taxonomic order, or watchlist query to try."
    )


def _error_response(description: str, detail: str, suggestion: str) -> dict:
    example = {"detail": detail, "suggestion": suggestion}
    return {
        "model": SuggestedErrorBody,
        "description": description,
        "content": {"application/json": {"example": example}},
    }


_SPECIES_404 = _error_response(
    "Unknown scientific name, or EP, EX, EW, or DD, which are not scored.",
    "No species named 'Not a mammal' is scored. Unknown names, and EP, EX, EW, and DD, are not served.",
    EXAMPLE_SPECIES,
)
_ORDER_404 = _error_response(
    "No scored species in that taxonomic order.",
    "No species in order 'NotAnOrder'.",
    EXAMPLE_ORDER,
)
_K_422 = _error_response(
    "k is larger than n.",
    "k cannot exceed n.",
    EXAMPLE_K_WITHIN_N,
)


def _text(value):
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except TypeError:
        pass
    text = str(value).strip()
    if text == "" or text.lower() == "nan":
        return None
    return text


_TRAIT_NUMBERS = (
    "body_mass_g",
    "diet_plant",
    "diet_vertebrate",
    "diet_invertebrate",
    "terrestrial",
    "marine",
    "freshwater",
    "aerial",
)


def _traits(row: dict) -> dict:
    features = species_feature_matrix(pd.DataFrame([row])).iloc[0]
    payload = {column: json_float(row.get(column)) for column in _TRAIT_NUMBERS}
    payload["log_body_mass"] = json_float(features["log_body_mass"])
    payload["island_endemicity"] = _text(row.get("island_endemicity"))
    return payload


def _species_payload(row: dict) -> dict:
    category = _text(row.get("iucn_category"))
    return {
        "scientific_name": row["scientific_name"],
        "order": row["taxonomic_order"],
        "family": row["family"],
        "genus": _text(row.get("genus")),
        "iucn_category": category,
        "threatened": threatened_flag(row.get("threatened_label")),
        "threat_score": json_float(row.get("threat_score")),
        "traits": _traits(row),
    }


def register_routes(app: FastAPI) -> None:
    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/metrics")
    def metrics():
        report = app.state.repo.metrics()
        if not report:
            raise HTTPException(status_code=404, detail="No training report is stored.")
        return report

    @app.get(
        "/species/{name}",
        responses={404: _SPECIES_404},
    )
    def species(
        name: str = PathParam(
            description="Scientific name. Spaces and underscores both match.",
            examples=[EXAMPLE_SPECIES],
            openapi_examples={
                "scored": {
                    "summary": "Red ruffed lemur, a scored species",
                    "value": EXAMPLE_SPECIES,
                }
            },
        ),
    ):
        """Published category, traits, and stored threat score for one mammal."""
        row = app.state.repo.get_species(normalize_name(name))
        if row is None:
            raise SuggestedError(
                404,
                (
                    f"No species named {name!r} is scored. "
                    "Unknown names, and EP, EX, EW, and DD, are not served."
                ),
                EXAMPLE_SPECIES,
            )
        return _species_payload(row)

    @app.get(
        "/watchlist",
        responses={404: _ORDER_404, 422: _K_422},
    )
    def watchlist(
        order: str = Query(
            ...,
            min_length=1,
            description="Taxonomic order.",
            examples=[EXAMPLE_ORDER],
            openapi_examples={
                "carnivora": {
                    "summary": "Order used with n=20",
                    "value": EXAMPLE_ORDER,
                }
            },
        ),
        n: int = Query(
            EXAMPLE_N,
            ge=1,
            le=200,
            description="How many of the highest stored scores to return.",
            examples=[EXAMPLE_N],
            openapi_examples={
                "twenty": {
                    "summary": "Documented watchlist length",
                    "value": EXAMPLE_N,
                }
            },
        ),
        k: int | None = Query(
            None,
            ge=1,
            le=200,
            description="Family-covering pick size. Defaults to min(5, n) and cannot exceed n.",
        ),
    ):
        """Highest stored scores in one order, plus a short family-covering pick.

        This does not fit a model. Scores were written when the service started.
        Example query: order=Carnivora&n=20.
        """
        if k is None:
            k = min(5, n)
        if k > n:
            raise SuggestedError(422, "k cannot exceed n.", EXAMPLE_K_WITHIN_N)
        stored_order = app.state.repo.order_name(order)
        if stored_order is None:
            raise SuggestedError(404, f"No species in order {order!r}.", EXAMPLE_ORDER)
        ranked = app.state.repo.highest_in_order(stored_order, n)
        picked = greedy_family_cover(ranked, k)
        return {
            "order": stored_order,
            "n": n,
            "k": k,
            "ranked": [_public_watch(row) for row in ranked],
            "greedy_pick": [_public_watch(row) for row in picked],
        }


def _public_watch(row: dict) -> dict:
    return {
        "scientific_name": row["scientific_name"],
        "family": row["family"],
        "iucn_category": row["iucn_category"],
        "threatened": row["threatened"],
        "threat_score": row["threat_score"],
    }


def create_app(repo=None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if repo is None:
            from services.gateway.bootstrap import bootstrap

            database_url = os.environ.get("DATABASE_URL")
            if not database_url:
                raise RuntimeError("DATABASE_URL is not set")
            csv_path = Path(os.environ.get("SPECIES_CSV", DEFAULT_SPECIES_CSV))
            if not csv_path.exists():
                raise RuntimeError(f"species CSV not found: {csv_path}")
            app.state.repo = bootstrap(database_url, csv_path)
            close = True
        else:
            app.state.repo = repo
            close = False
        yield
        if close:
            app.state.repo.close()

    app = FastAPI(
        title="Extinction risk rank",
        summary="Trait scores for mammals, compared with published IUCN categories.",
        lifespan=lifespan,
    )

    @app.exception_handler(SuggestedError)
    async def suggested_error(_request: Request, exc: SuggestedError):
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail, "suggestion": exc.suggestion},
        )

    register_routes(app)
    return app


app = create_app()
