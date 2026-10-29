package com.anatole.research;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.Assumptions;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.HashSet;
import java.util.List;
import java.util.UUID;
import static org.junit.jupiter.api.Assertions.*;

/** Uses the real authentication boundary; no HTTP service or live registry. */
class GatewayCredentialLifecycleTest {
    private final ObjectMapper mapper = new ObjectMapper();

    private ObjectNode client(String subject, String token) {
        ObjectNode node = mapper.createObjectNode();
        node.put("subject", subject).put("tenant", "synthetic-team");
        node.put("token_sha256", GatewaySecurity.sha256(token.getBytes(StandardCharsets.UTF_8)));
        node.putArray("permissions").add("research:read");
        return node;
    }

    private void assertStages(String added, String rotated, String revoked,
                              JsonNode employees, String ownerToken) throws Exception {
        GatewaySecurity oldProcess = new GatewaySecurity(mapper, added);
        GatewaySecurity updatedProcess = new GatewaySecurity(mapper, rotated);
        GatewaySecurity revokedProcess = new GatewaySecurity(mapper, revoked);
        assertEquals(10, employees.size());
        HashSet<String> subjects = new HashSet<>();
        for (JsonNode employee : employees) {
            String subject = employee.path("subject").asText();
            String oldToken = employee.path("old_token").asText();
            String newToken = employee.path("new_token").asText();
            assertTrue(subjects.add(subject), "Every employee must have a distinct identity");
            assertFalse(oldToken.equals(newToken), "Rotation must replace the credential");
            assertEquals(subject, oldProcess.authenticate(oldToken).subject());
            assertNull(oldProcess.authenticate(newToken), "Preparing a file does not update an old process");
            assertNull(updatedProcess.authenticate(oldToken), "Old token must be rejected after reload");
            GatewaySecurity.Client identity = updatedProcess.authenticate(newToken);
            assertNotNull(identity, "New token must authenticate after reload");
            assertEquals(subject, identity.subject());
            assertEquals(employee.path("tenant").asText(), identity.tenant());
            assertFalse(identity.permissions().contains("admin:governance"), "Rotation must not grant admin");
            assertEquals(new HashSet<>(mapper.convertValue(employee.path("permissions"), List.class)),
                         new HashSet<>(identity.permissions()), "Rotation must preserve permission scope");
            assertNull(updatedProcess.authenticate(newToken + "changed"));
            assertNull(revokedProcess.authenticate(oldToken));
            assertNull(revokedProcess.authenticate(newToken), "Revoked employee has no registered credential");
        }
        for (GatewaySecurity security : List.of(oldProcess, updatedProcess, revokedProcess)) {
            assertEquals("synthetic-owner", security.authenticate(ownerToken).subject());
            assertFalse(security.authenticate(ownerToken).permissions().contains("admin:governance"));
        }
    }

    @Test void tenEmployeesRotateAndRevokeOnlyAfterRegistryReload() throws Exception {
        String owner = "synthetic-owner-" + UUID.randomUUID();
        ArrayNode added = mapper.createArrayNode().add(client("synthetic-owner", owner));
        ArrayNode rotated = mapper.createArrayNode().add(client("synthetic-owner", owner));
        ArrayNode revoked = mapper.createArrayNode().add(client("synthetic-owner", owner));
        ArrayNode employees = mapper.createArrayNode();
        for (int index = 0; index < 10; index++) {
            String subject = "synthetic-employee-" + index;
            String oldToken = "synthetic-old-" + UUID.randomUUID();
            String newToken = "synthetic-new-" + UUID.randomUUID();
            added.add(client(subject, oldToken));
            rotated.add(client(subject, newToken));
            ObjectNode employee = employees.addObject();
            employee.put("subject", subject).put("tenant", "synthetic-team");
            employee.put("old_token", oldToken).put("new_token", newToken);
            employee.putArray("permissions").add("research:read");
        }
        assertStages(mapper.writeValueAsString(added), mapper.writeValueAsString(rotated),
                     mapper.writeValueAsString(revoked), employees, owner);
    }

    @Test void pythonCliGeneratedTenEmployeeLifecycleMatchesGatewayAuthentication() throws Exception {
        String location = System.getProperty("access.lifecycle.fixture");
        Assumptions.assumeTrue(location != null, "Opt-in bridge from isolated Python CLI lifecycle fixture");
        JsonNode fixture = mapper.readTree(Files.readString(Path.of(location)));
        assertTrue(fixture.path("synthetic_only").asBoolean(false));
        assertStages(fixture.path("added").path("CLIENTS_JSON").asText(),
                     fixture.path("rotated").path("CLIENTS_JSON").asText(),
                     fixture.path("revoked").path("CLIENTS_JSON").asText(),
                     fixture.path("employees"), fixture.path("owner_token").asText());
    }
}
