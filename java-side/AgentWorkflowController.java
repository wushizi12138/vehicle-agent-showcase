package com.dealer.ai.api;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.dealer.ai.common.BizException;
import com.dealer.ai.common.ErrorCode;
import com.dealer.ai.security.CurrentUser;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.util.LinkedHashMap;
import java.util.Map;

/**
 * Agent 工作流恢复代理。
 *
 * <p>小程序只认 Java 一个域名，人工确认后的 resume 请求经 Java 转发给 Python Agent。
 * Java 在这里做三件事：
 * <ol>
 *   <li>校验当前用户身份（由 JWT 解析出的 CurrentUser，不信前端传的）</li>
 *   <li>写审计日志——谁在什么时候确认了什么</li>
 *   <li>转发给 Python，由 Python 用 Command(resume) 恢复图</li>
 * </ol>
 * <p>权限审计收口在 Java，Python 不做权限判断——避免两处都判权限、结果判得不一样。
 *
 * <p>实现说明：用 JDK 原生 HttpClient 而不是 Spring RestClient。原因有二，
 * 详见下方构造函数的注释。
 */
@RestController
@RequestMapping("/api/v1/agent/workflow")
public class AgentWorkflowController {

    private static final Logger log = LoggerFactory.getLogger(AgentWorkflowController.class);

    private final HttpClient httpClient;
    private final ObjectMapper objectMapper;
    private final String agentBaseUrl;
    private final String internalToken;

    public AgentWorkflowController(
            @Value("${agent.base-url:http://127.0.0.1:8788}") String agentBaseUrl,
            @Value("${agent.internal-token:}") String internalToken) {
        this.agentBaseUrl = agentBaseUrl.replaceAll("/+$", "");
        this.internalToken = internalToken;
        this.objectMapper = new ObjectMapper();
        // 两个设置都是必须的：
        // 1) HTTP_1_1：JDK HttpClient 默认尝试 h2c 升级，uvicorn 不支持，
        //    升级协商会让 uvicorn 收到 "Invalid HTTP request"、body 丢失（Python 报 422）
        // 2) NO_PROXY：环境里配了 HTTPS_PROXY，而 Java 不读 NO_PROXY 环境变量，
        //    默认 ProxySelector 会把本地回环请求也发给代理
        this.httpClient = HttpClient.newBuilder()
                .version(HttpClient.Version.HTTP_1_1)
                .proxy(HttpClient.Builder.NO_PROXY)
                .connectTimeout(Duration.ofSeconds(10))
                .build();
    }

    /**
     * 人工确认后恢复图流程。
     *
     * <p>请求体原样转发给 Python（典型内容：{@code {"approved": true, "items": [...]}}），
     * 并注入服务端解析出的用户身份。
     */
    @PostMapping("/{threadId}/resume")
    public ApiResponse<Map<String, Object>> resume(
            @PathVariable String threadId,
            @RequestBody Map<String, Object> decision,
            @RequestHeader(value = "Authorization", required = false) String authorization,
            CurrentUser user) {

        if (threadId == null || threadId.length() > 255) {
            throw new BizException(ErrorCode.PARAM_INVALID, "threadId 不合法");
        }
        // 审计：谁在什么时候确认了哪个流程
        log.info("agent workflow resume: thread={} account={} role={} dealer={} decision={}",
                threadId, user.accountId(), user.role(), user.dealerId(), decision);

        Map<String, Object> payload = new LinkedHashMap<>(decision);
        // 身份以服务端解析为准，Python 侧不再信前端
        payload.put("_account_id", user.accountId());
        payload.put("_role", user.role());
        payload.put("_dealer_id", user.dealerId());
        // 透传用户登录态：Python 恢复图后要调 Java 写库接口，没有 token 会 401
        if (authorization != null && authorization.startsWith("Bearer ")) {
            payload.put("_token", authorization.substring(7));
        }

        try {
            String json = objectMapper.writeValueAsString(payload);
            HttpRequest request = HttpRequest.newBuilder()
                    .uri(URI.create(agentBaseUrl + "/v1/workflow/" + threadId + "/resume"))
                    .header("Content-Type", "application/json")
                    .header("X-Agent-Token", internalToken)
                    .timeout(Duration.ofSeconds(30))
                    .POST(HttpRequest.BodyPublishers.ofString(json, StandardCharsets.UTF_8))
                    .build();

            HttpResponse<String> response =
                    httpClient.send(request, HttpResponse.BodyHandlers.ofString(StandardCharsets.UTF_8));

            if (response.statusCode() >= 400) {
                log.error("agent resume got {} from python: {}", response.statusCode(), response.body());
                throw new BizException(ErrorCode.AGENT_FALLBACK, "智能助手暂时不可用，请稍后重试");
            }

            @SuppressWarnings("unchecked")
            Map<String, Object> result = objectMapper.readValue(response.body(), Map.class);
            return ApiResponse.ok(result);
        } catch (BizException e) {
            throw e;
        } catch (Exception e) {
            log.error("agent workflow resume failed: thread={}", threadId, e);
            throw new BizException(ErrorCode.AGENT_FALLBACK, "智能助手暂时不可用，请稍后重试");
        }
    }
}
