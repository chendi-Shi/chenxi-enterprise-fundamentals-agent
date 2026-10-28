package com.anatole.research;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.jupiter.api.Test;
import java.nio.charset.StandardCharsets;
import static org.junit.jupiter.api.Assertions.*;
class GatewaySecurityTest {
    @Test void tokenCannotChooseAnotherIdentity() throws Exception {
        String token="unit-test-token-longer-than-thirty-two-characters";
        String hash=GatewaySecurity.sha256(token.getBytes(StandardCharsets.UTF_8));
        GatewaySecurity security=new GatewaySecurity(new ObjectMapper(),"[{\"subject\":\"alice\",\"tenant\":\"team-a\",\"token_sha256\":\""+hash+"\",\"permissions\":[\"research:read\"]}]");
        assertEquals("team-a",security.authenticate(token).tenant());
        assertEquals("alice",security.authenticate(token).subject());
        assertNull(security.authenticate(token+"changed"));
        assertNull(security.authenticate("short"));
    }
    @Test void noDefaultCredentials() {
        assertThrows(IllegalArgumentException.class,()->new GatewaySecurity(new ObjectMapper(),"[]"));
    }
    @Test void onlyKnownRoutesAndMethodsHavePermission(){
        assertNull(RoutePolicy.permission("POST","/api/tools/run_shell"));
        assertNull(RoutePolicy.permission("DELETE","/api/runs"));
        assertNull(RoutePolicy.permission("GET","/api/../admin"));
        assertEquals("research:run",RoutePolicy.permission("POST","/api/runs"));
        assertEquals("research:review",RoutePolicy.permission("POST","/api/runs/00000000-0000-0000-0000-000000000000/review"));
    }

    @Test void ambiguousIdentitiesAndHashesFailClosed() throws Exception {
        String token="unit-test-token-longer-than-thirty-two-characters";
        String hash=GatewaySecurity.sha256(token.getBytes(StandardCharsets.UTF_8));
        String first="{\"subject\":\"alice\",\"tenant\":\"team-a\",\"token_sha256\":\""+hash+"\",\"permissions\":[\"research:read\"]}";
        String second=first.replace("alice","bob");
        assertThrows(IllegalArgumentException.class,()->new GatewaySecurity(new ObjectMapper(),"["+first+","+first+"]"));
        assertThrows(IllegalArgumentException.class,()->new GatewaySecurity(new ObjectMapper(),"["+first+","+second+"]"));
        assertThrows(IllegalArgumentException.class,()->new GatewaySecurity(new ObjectMapper(),"["+first.replace("alice","")+"]"));
        assertThrows(IllegalArgumentException.class,()->new GatewaySecurity(new ObjectMapper(),"["+first.replace("research:read","*")+"]"));
    }
    @Test void invalidConfigDoesNotReflectRawSecrets() {
        String secret="private-config-marker-should-never-be-logged";
        var error=assertThrows(IllegalArgumentException.class,()->new GatewaySecurity(new ObjectMapper(),"{bad:"+secret));
        assertFalse(error.getMessage().contains(secret));
        assertNull(error.getCause());
    }
}
