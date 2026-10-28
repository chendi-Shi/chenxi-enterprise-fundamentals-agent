package com.anatole.research;

import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

import static org.junit.jupiter.api.Assertions.*;

class GatewayConfigurationTest {
    @Test void discoveredPrivateHostPortUsesHttp(){
        assertEquals("http://research-python.internal:10000",GatewayController.resolvePythonUrl("","research-python.internal:10000"));
        assertEquals("http://[::1]:8000",GatewayController.resolvePythonUrl(null,"[::1]:8000"));
    }

    @Test void explicitUrlWinsEvenWhenUnusedDiscoveryValueIsInvalid(){
        assertEquals("https://python.example.test",GatewayController.resolvePythonUrl("https://python.example.test/","not a host"));
    }

    @Test void absentConfigurationKeepsDockerDefault(){
        assertEquals("http://python-api:8000",GatewayController.resolvePythonUrl("",""));
        assertEquals("http://python-api:8000",GatewayController.resolvePythonUrl(null,null));
    }

    @ParameterizedTest
    @ValueSource(strings={"http:///missing-host","http:relative","ftp://python.internal","http://user:secret@python.internal", "http://python.internal?key=secret",
        "http://python.internal#secret","https://bad host","http://python.internal:0","http://python.internal:65536"})
    void invalidExplicitUrlFailsWithoutFallingBackOrEchoingConfig(String value){
        var failure=assertThrows(IllegalArgumentException.class,()->GatewayController.resolvePythonUrl(value,"valid.internal:8000"));
        assertEquals("Invalid Python service URL configuration",failure.getMessage());
        assertNull(failure.getCause());
    }

    @ParameterizedTest
    @ValueSource(strings={"http://python.internal:8000","user:secret@python.internal:8000","python.internal:8000/path","python.internal:8000?secret",
        "python.internal:8000#secret",":8000","bad host:8000","python.internal:0","python.internal:65536"})
    void malformedDiscoveryValueFailsClosed(String value){
        assertThrows(IllegalArgumentException.class,()->GatewayController.resolvePythonUrl("",value));
    }
}
