package com.anatole.research;

import org.junit.jupiter.api.Test;
import static org.junit.jupiter.api.Assertions.*;

class ExperimentRoutePolicyTest {
    private static final String STUDY = "5ce7f7d6-6506-4c84-9ba3-898830903ee1";
    private static final String RUN = "cb67c62e-84bf-4f19-94e4-c10718299748";

    @Test void experimentReadsAndSubmissionsRetainTheirDistinctCapabilities() {
        assertEquals("research:read", RoutePolicy.permission("GET", "/api/experiments"));
        assertEquals("research:run", RoutePolicy.permission("POST", "/api/experiments"));
        assertEquals("research:read", RoutePolicy.permission("GET", "/api/experiments/" + STUDY));
        assertEquals("research:run", RoutePolicy.permission("POST", "/api/experiments/" + STUDY + "/runs"));
        assertEquals("research:read", RoutePolicy.permission("GET", "/api/experiments/" + STUDY + "/samples/" + RUN));
        assertEquals("research:review", RoutePolicy.permission("POST", "/api/experiments/" + STUDY + "/samples/" + RUN + "/rating"));
        assertEquals("research:review", RoutePolicy.permission("POST", "/api/experiments/" + STUDY + "/samples/" + RUN + "/evaluation"));
        assertEquals("data:write", RoutePolicy.permission("POST", "/api/datasets/import"));
        assertEquals("data:write", RoutePolicy.permission("POST", "/api/documents/import"));
    }

    @Test void configurationMutationAndUnknownExperimentRoutesAreNotForwarded() {
        assertNull(RoutePolicy.permission("PATCH", "/api/experiments/" + STUDY));
        assertNull(RoutePolicy.permission("DELETE", "/api/experiments/" + STUDY));
        assertNull(RoutePolicy.permission("POST", "/api/experiments/" + STUDY + "/configuration"));
        assertNull(RoutePolicy.permission("GET", "/api/experiments/not-a-study-id"));
        assertNull(RoutePolicy.permission("GET", "/api/datasets/import"));
        assertNull(RoutePolicy.permission("GET", "/api/documents/import"));
        assertNull(RoutePolicy.permission("POST", "/api/experiments/" + STUDY + "/samples/" + RUN + "/admin-rating"));
        assertNull(RoutePolicy.permission("GET", "/api/experiments/" + STUDY + "/samples/" + RUN + "/evaluation"));
        assertNull(RoutePolicy.permission("PUT", "/api/experiments/" + STUDY + "/samples/" + RUN + "/evaluation"));
    }
}
