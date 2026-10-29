package com.anatole.research;
import java.util.List;
public final class RoutePolicy {
    private record Route(String method,String pattern,String permission){}
    private static final String UUID="[0-9a-fA-F-]{36}";
    private static final List<Route> ROUTES=List.of(
        new Route("GET","/api/status","research:read"),
        new Route("GET","/api/usage","research:read"),
        new Route("GET","/api/admin/principals","admin:governance"),
        new Route("PATCH","/api/admin/principals/[A-Za-z0-9_.:@-]{1,128}","admin:governance"),
        new Route("GET","/api/admin/limits","admin:governance"),
        new Route("PATCH","/api/admin/limits","admin:governance"),
        new Route("GET","/api/admin/operations","admin:governance"),
        new Route("POST","/api/admin/alerts/"+UUID+"/ack","admin:governance"),
        new Route("POST","/api/admin/alerts/"+UUID+"/resolve","admin:governance"),
        new Route("GET","/api/resources","data:read"),
        new Route("POST","/api/datasets","data:write"),
        new Route("POST","/api/datasets/import","data:write"),
        new Route("POST","/api/documents","data:write"),
        new Route("POST","/api/documents/import","data:write"),
        new Route("POST","/api/runs","research:run"),
        new Route("GET","/api/runs","research:read"),
        new Route("GET","/api/runs/"+UUID,"research:read"),
        new Route("POST","/api/runs/"+UUID+"/review","research:review"),
        new Route("POST","/api/runs/"+UUID+"/retry","research:run"),
        new Route("GET","/api/experiments","research:read"),
        new Route("POST","/api/experiments","research:run"),
        new Route("GET","/api/experiments/"+UUID,"research:read"),
        new Route("POST","/api/experiments/"+UUID+"/runs","research:run"),
        new Route("GET","/api/experiments/"+UUID+"/samples/"+UUID,"research:read"),
        new Route("POST","/api/experiments/"+UUID+"/samples/"+UUID+"/rating","research:review"),
        new Route("POST","/api/experiments/"+UUID+"/samples/"+UUID+"/evaluation","research:review"),
        new Route("GET","/api/audit","audit:read")
    );
    public static String permission(String method,String path){
        return ROUTES.stream().filter(r->r.method.equals(method)&&path.matches(r.pattern)).map(Route::permission).findFirst().orElse(null);
    }
}
