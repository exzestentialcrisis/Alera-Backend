from app.admin.assignment_router import router


def test_admin_assignment_routes_are_read_only_for_residents():
    routes = {(route.path, method) for route in router.routes for method in route.methods}
    assert ("/households/{household_id}/residents/{patient_id}/assignment-history", "GET") in routes
    assert not any("/transfer" in path for path, _ in routes)
    assert ("/households/{household_id}/caregivers/{user_id}/deactivate", "POST") in routes
