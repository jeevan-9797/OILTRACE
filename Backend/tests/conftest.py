import os
import sys
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from postgrest.exceptions import APIError


def missing_batch_rpc():
    return APIError({
        "code": "PGRST202",
        "message": "Could not find the function public.persist_spill_detection_batch"
                   "(p_ai_rows, p_spill_rows) in the schema cache",
    })

# Ensure backend root is in sys.path
BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

# Provide dummy env vars if not present
os.environ.setdefault("SUPABASE_URL", "https://mock-test-project.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "mock-anon-key-for-testing")

from app.main import app


@pytest.fixture
def client():
    return TestClient(app)
