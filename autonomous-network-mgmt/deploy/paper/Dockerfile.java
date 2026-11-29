FROM maven:3.9.9-eclipse-temurin-17@sha256:f58d59b6273e785ac0a4477f6e9b5ba1d7731c75b906c0f7b34076f1851318cc AS build
WORKDIR /src
ARG MODULE
COPY contracts/paper contracts/paper
COPY collector-service/pom.xml collector-service/
COPY collector-service/src collector-service/src
COPY orchestrator-service/pom.xml orchestrator-service/
COPY orchestrator-service/src orchestrator-service/src
RUN --mount=type=cache,target=/root/.m2,sharing=locked \
    mvn -B -ntp -f "$MODULE/pom.xml" -Ppaper package && \
    cp "$MODULE/target/$MODULE-0.0.1-SNAPSHOT.jar" /paper.jar

FROM eclipse-temurin:17.0.15_6-jre-jammy@sha256:c831c9b41c682d013944b2b4fa4b7f59685cd7f237da58f88302f2299fe7aecf
WORKDIR /opt/paper
COPY --from=build /paper.jar /opt/paper/app.jar
USER 10001:10001
ENV PAPER_HOST=0.0.0.0
HEALTHCHECK --interval=5s --timeout=4s --start-period=20s --retries=10 \
    CMD curl --fail --silent --max-time 3 "http://127.0.0.1:${PAPER_PORT}/health" > /dev/null
ENTRYPOINT ["java", "-Xms32m", "-Xmx256m", "-XX:ActiveProcessorCount=4", "-jar", "/opt/paper/app.jar"]
