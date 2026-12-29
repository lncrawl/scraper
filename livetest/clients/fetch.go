// One request with Go's own HTTP client, for own_matrix.py: its connection is not Python's.
// Reads {"method","url","headers":[[name,value]],"proxy","timeout"} and prints what came back.
package main

import (
	"encoding/base64"
	"encoding/json"
	"io"
	"net/http"
	"net/url"
	"os"
	"time"
)

func main() {
	var ask struct {
		Method, Url, Proxy string
		Headers            [][2]string
		Timeout            float64
	}
	out := map[string]any{}
	defer func() { json.NewEncoder(os.Stdout).Encode(out) }()
	if err := json.NewDecoder(os.Stdin).Decode(&ask); err != nil {
		out["error"] = err.Error()
		return
	}
	transport := &http.Transport{ForceAttemptHTTP2: true}
	if ask.Proxy != "" {
		proxy, err := url.Parse(ask.Proxy)
		if err != nil {
			out["error"] = "bad proxy"
			return
		}
		transport.Proxy = http.ProxyURL(proxy)
	}
	client := &http.Client{
		Transport:     transport,
		Timeout:       time.Duration(ask.Timeout * float64(time.Second)),
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	request, err := http.NewRequest(ask.Method, ask.Url, nil)
	if err != nil {
		out["error"] = err.Error()
		return
	}
	// An empty value keeps Go from sending its default name.
	request.Header.Set("User-Agent", "")
	for _, header := range ask.Headers {
		request.Header.Set(header[0], header[1])
	}
	response, err := client.Do(request)
	if err != nil {
		out["error"] = "no answer"
		return
	}
	defer response.Body.Close()
	body, _ := io.ReadAll(io.LimitReader(response.Body, 65536))
	headers := map[string]string{}
	for name, values := range response.Header {
		headers[name] = values[0]
	}
	out["status"], out["proto"], out["headers"] = response.StatusCode, response.Proto, headers
	out["body"] = base64.StdEncoding.EncodeToString(body)
}
