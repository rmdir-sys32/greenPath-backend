import os
import httpx
import asyncio
import statistics
from datetime import datetime
from typing import List, Optional, Dict, Any
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient
import uvicorn


# Load environment variables
load_dotenv()

app = FastAPI(
    title="GreenPath Healthy Routing API",
    description="Pollution-aware routing using Mapbox Directions + OpenWeatherMap AQI data.",
    version="2.1.0"
)

# CORS Configuration
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ─── Configuration ────────────────────────────────────────────────

MAPBOX_TOKEN = os.getenv("MAPBOX_ACCESS_TOKEN")
OPENWEATHER_API_KEY = os.getenv("OPENWEATHER_API_KEY")
MONGODB_URI = os.getenv("MONGODB_URL")  # .env has MONGODB_URL

MAPBOX_DIRECTIONS_URL = "https://api.mapbox.com/directions/v5/mapbox/driving"

# MongoDB setup
db_client = None
db = None
aqi_cache = None

@app.on_event("startup")
async def startup_db():
    global db_client, db, aqi_cache
    if MONGODB_URI:
        db_client = AsyncIOMotorClient(MONGODB_URI)
        db = db_client["greenpath"]
        aqi_cache = db["aqi_cache"]
        print("[OK] MongoDB connected")
    else:
        print("[WARN] MONGODB_URI not set - AQI caching disabled")

@app.on_event("shutdown")
async def shutdown_db():
    if db_client:
        db_client.close()

# ─── Data Models ──────────────────────────────────────────────────

class RouteRequest(BaseModel):
    start_lat: float
    start_lon: float
    end_lat: float
    end_lon: float


class RouteCandidate(BaseModel):
    geometry: Dict[str, Any]
    duration: float
    distance: float


class ScoreRoutesRequest(BaseModel):
    start_lat: float
    start_lon: float
    end_lat: float
    end_lon: float
    routes: List[RouteCandidate]

class AQISample(BaseModel):
    lat: float
    lon: float
    pm2_5: float

class ScoredRouteInfo(BaseModel):
    index: int
    is_best: bool
    avg_pm2_5: float
    duration_min: float
    distance_km: float
    geometry: Dict[str, Any]
    aqi_samples: List[AQISample]
    google_maps_url: str

class RouteResponse(BaseModel):
    routes: List[ScoredRouteInfo]
    best_index: int

# ─── Helper Functions ─────────────────────────────────────────────

async def fetch_aqi(client: httpx.AsyncClient, lat: float, lon: float) -> float:
    """Fetch PM2.5 from OpenWeatherMap and cache in MongoDB."""
    if not OPENWEATHER_API_KEY:
        print("[WARN] OPENWEATHER_API_KEY not set. Returning 0.0 for AQI.")
        return 0.0

    url = f"http://api.openweathermap.org/data/2.5/air_pollution?lat={lat}&lon={lon}&appid={OPENWEATHER_API_KEY}"
    
    try:
        resp = await client.get(url, timeout=5.0)
        resp.raise_for_status()
        data = resp.json()
        pm2_5 = float(data['list'][0]['components']['pm2_5'])
        
        # Store in MongoDB if available
        if aqi_cache is not None:
            await aqi_cache.insert_one({
                "location": {"type": "Point", "coordinates": [lon, lat]},
                "pm2_5": pm2_5,
                "timestamp": datetime.utcnow()
            })
        
        return pm2_5
    except (httpx.RequestError, KeyError, IndexError, ValueError) as e:
        print(f"Error fetching AQI for ({lat}, {lon}): {e}")
        return 0.0

async def get_mapbox_routes(
    client: httpx.AsyncClient,
    start_lon: float, start_lat: float,
    end_lon: float, end_lat: float
) -> Dict[str, Any]:
    """Fetch up to 4 routes from Mapbox Directions API (1 main + 3 alternatives)."""
    if not MAPBOX_TOKEN:
        raise HTTPException(status_code=500, detail="MAPBOX_ACCESS_TOKEN not configured")
    
    coordinates = f"{start_lon},{start_lat};{end_lon},{end_lat}"
    url = f"{MAPBOX_DIRECTIONS_URL}/{coordinates}"
    
    params = {
        "alternatives": "true",  # Returns up to 3 alternatives
        "geometries": "geojson",
        "overview": "full",
        "steps": "false",
        "access_token": MAPBOX_TOKEN,
    }
    
    try:
        resp = await client.get(url, params=params, timeout=10.0)
        resp.raise_for_status()
        return resp.json()
    except httpx.RequestError as e:
        raise HTTPException(status_code=503, detail=f"Mapbox routing unavailable: {str(e)}")

def sample_route_points(coordinates: List[List[float]], num_samples: int = 8) -> List[List[float]]:
    """Sample equidistant points from route coordinates."""
    if not coordinates:
        return []
    total_points = len(coordinates)
    if total_points <= num_samples:
        return coordinates
    step = (total_points - 1) / (num_samples - 1)
    indices = [int(i * step) for i in range(num_samples)]
    if indices[-1] != total_points - 1:
        indices[-1] = total_points - 1
    return [coordinates[i] for i in indices]

def build_google_maps_url(
    start_lat: float, start_lon: float,
    end_lat: float, end_lon: float,
    waypoints: List[List[float]]
) -> str:
    """Build Google Maps directions URL with waypoints."""
    base = "https://www.google.com/maps/dir/?api=1"
    origin = f"&origin={start_lat},{start_lon}"
    destination = f"&destination={end_lat},{end_lon}"
    travelmode = "&travelmode=driving"
    
    if waypoints and len(waypoints) > 2:
        intermediate = waypoints[1:-1]
        step = max(1, len(intermediate) // 9)
        sampled = intermediate[::step][:9]
        wp_str = "|".join(f"{pt[1]},{pt[0]}" for pt in sampled)
        waypoints_param = f"&waypoints={wp_str}"
    else:
        waypoints_param = ""
    
    return f"{base}{origin}{destination}{travelmode}{waypoints_param}"


async def score_routes_from_candidates(
    client: httpx.AsyncClient,
    start_lat: float,
    start_lon: float,
    end_lat: float,
    end_lon: float,
    route_candidates: List[RouteCandidate],
) -> RouteResponse:
    """Score every provided route candidate by AQI and return all routes sorted by PM2.5."""
    if not route_candidates:
        raise HTTPException(status_code=404, detail="No routes found between these locations.")

    scored_routes = []

    for route_candidate in route_candidates:
        coordinates = route_candidate.geometry.get("coordinates", [])
        if not coordinates:
            continue

        sample_points = sample_route_points(coordinates, num_samples=8)
        aqi_tasks = [fetch_aqi(client, pt[1], pt[0]) for pt in sample_points]
        aqi_scores = await asyncio.gather(*aqi_tasks)

        avg_pm2_5 = statistics.mean(aqi_scores) if aqi_scores else 0.0

        scored_routes.append({
            "route_data": {
                "geometry": route_candidate.geometry,
                "duration": route_candidate.duration,
                "distance": route_candidate.distance,
            },
            "avg_pm2_5": avg_pm2_5,
            "duration": route_candidate.duration,
            "distance": route_candidate.distance,
            "sample_points": sample_points,
            "aqi_scores": list(aqi_scores),
        })

    if not scored_routes:
        raise HTTPException(status_code=404, detail="No valid routes found in request.")

    scored_routes.sort(key=lambda x: x["avg_pm2_5"])

    response_routes = []
    for i, sr in enumerate(scored_routes):
        response_routes.append(ScoredRouteInfo(
            index=i,
            is_best=(i == 0),
            avg_pm2_5=round(sr["avg_pm2_5"], 2),
            duration_min=round(sr["duration"] / 60, 1),
            distance_km=round(sr["distance"] / 1000, 2),
            geometry=sr["route_data"]["geometry"],
            aqi_samples=[
                AQISample(lat=pt[1], lon=pt[0], pm2_5=round(aqi, 2))
                for pt, aqi in zip(sr["sample_points"], sr["aqi_scores"])
            ],
            google_maps_url=build_google_maps_url(
                start_lat,
                start_lon,
                end_lat,
                end_lon,
                sample_route_points(sr["route_data"]["geometry"]["coordinates"], num_samples=15),
            ),
        ))

    return RouteResponse(routes=response_routes, best_index=0)

# ─── Endpoints ────────────────────────────────────────────────────

@app.post("/get-clean-route", response_model=RouteResponse)
async def get_clean_route(req: RouteRequest):
    """
    Returns up to 4 scored routes from Mapbox with per-route AQI data.
    Routes are ranked by PM2.5 — index 0 is the greenest.
    """
    async with httpx.AsyncClient() as client:
        mapbox_data = await get_mapbox_routes(
            client, req.start_lon, req.start_lat, req.end_lon, req.end_lat
        )

        routes = mapbox_data.get("routes", [])
        if not routes:
            raise HTTPException(status_code=404, detail="No routes found between these locations.")

        candidates = [
            RouteCandidate(
                geometry=route["geometry"],
                duration=float(route["duration"]),
                distance=float(route["distance"]),
            )
            for route in routes
        ]

        return await score_routes_from_candidates(
            client=client,
            start_lat=req.start_lat,
            start_lon=req.start_lon,
            end_lat=req.end_lat,
            end_lon=req.end_lon,
            route_candidates=candidates,
        )


@app.post("/score-routes", response_model=RouteResponse)
async def score_routes(req: ScoreRoutesRequest):
    """Score all routes sent by the frontend; return every route sorted by AQI."""
    async with httpx.AsyncClient() as client:
        return await score_routes_from_candidates(
            client=client,
            start_lat=req.start_lat,
            start_lon=req.start_lon,
            end_lat=req.end_lat,
            end_lon=req.end_lon,
            route_candidates=req.routes,
        )

@app.get("/health")
async def health_check():
    return {
        "status": "healthy",
        "service": "greenpath-backend-2",
        "routing": "Mapbox Directions API",
        "mongodb": "connected" if db_client else "not configured"
    }

if __name__ == "__main__":
    uvicorn.run("main:app", port=8000, reload=True)
