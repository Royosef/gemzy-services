"""All Gemzy Business routers, in registration order."""

from .batch import router as batch_router
from .catalog import router as catalog_router
from .orgs_router import router as orgs_router
from .presets import router as presets_router
from .review import router as review_router

BUSINESS_ROUTERS = [orgs_router, catalog_router, batch_router, review_router, presets_router]
