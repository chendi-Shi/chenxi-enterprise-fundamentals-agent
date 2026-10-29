package com.anatole.research;

import ch.qos.logback.classic.Logger;
import ch.qos.logback.classic.spi.ILoggingEvent;
import ch.qos.logback.core.read.ListAppender;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.Arguments;
import org.junit.jupiter.params.provider.MethodSource;
import org.slf4j.LoggerFactory;

import java.io.IOException;
import java.net.ConnectException;
import java.net.NoRouteToHostException;
import java.net.UnknownHostException;
import java.net.http.HttpConnectTimeoutException;
import java.net.http.HttpTimeoutException;
import java.util.stream.Stream;

import static org.junit.jupiter.api.Assertions.*;

class GatewayDiagnosticsTest {
    static final String PRIVATE_DETAIL="https://private.invalid/path?token=synthetic-secret "
        +"claims=synthetic-identity body=synthetic-private-body";

    static Stream<Arguments> failures(){
        return Stream.of(
            Arguments.of(new HttpTimeoutException(PRIVATE_DETAIL),"http_timeout"),
            Arguments.of(new HttpConnectTimeoutException(PRIVATE_DETAIL),"http_timeout"),
            Arguments.of(new ConnectException(PRIVATE_DETAIL),"connection_failure"),
            Arguments.of(new UnknownHostException(PRIVATE_DETAIL),"connection_failure"),
            Arguments.of(new NoRouteToHostException(PRIVATE_DETAIL),"connection_failure"),
            Arguments.of(new IOException(PRIVATE_DETAIL,new IllegalStateException(PRIVATE_DETAIL)),"io_failure"),
            Arguments.of(new InterruptedException(PRIVATE_DETAIL),"interrupted")
        );
    }

    @ParameterizedTest
    @MethodSource("failures")
    void recordsOnlyFixedCategoryExceptionClassAndElapsedTime(Exception failure,String category){
        Logger logger=(Logger)LoggerFactory.getLogger(GatewayController.class);
        ListAppender<ILoggingEvent> captured=new ListAppender<>();
        captured.start();
        logger.addAppender(captured);
        try{
            GatewayController.recordProxyFailure(failure,System.nanoTime());
            assertEquals(1,captured.list.size());
            ILoggingEvent event=captured.list.getFirst();
            String expectedPrefix="gateway_proxy_failure category="+category+" exception_class="
                +failure.getClass().getSimpleName()+" elapsed_ms=";
            assertTrue(event.getFormattedMessage().startsWith(expectedPrefix));
            String elapsed=event.getFormattedMessage().substring(expectedPrefix.length());
            assertTrue(elapsed.matches("[0-9]+"));
            assertTrue(Long.parseLong(elapsed)>=0);
            assertNull(event.getThrowableProxy(),"Do not attach an exception or stack trace to the log");
            assertEquals(3,event.getArgumentArray().length);
            assertEquals(category,event.getArgumentArray()[0]);
            assertEquals(failure.getClass().getSimpleName(),event.getArgumentArray()[1]);
            assertInstanceOf(Long.class,event.getArgumentArray()[2]);
            assertFalse(event.getFormattedMessage().contains(PRIVATE_DETAIL));
            assertFalse(event.getFormattedMessage().contains("synthetic-secret"));
            assertFalse(event.getFormattedMessage().contains("synthetic-identity"));
            assertFalse(event.getFormattedMessage().contains("synthetic-private-body"));
        }finally{
            logger.detachAppender(captured);
            captured.stop();
        }
    }
}
