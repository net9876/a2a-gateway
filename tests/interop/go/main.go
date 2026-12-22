// Test agent and caller on the Go A2A SDK, the counterpart of ../js:
//
//	interop agent <port> <binding> <version>
//	interop caller <card URL> <binding> <version>
//
// The agent signs its card with INTEROP_CARD_KEY (PKCS#8, base64). The caller sends
// INTEROP_TOKEN and prints what the SDK understood as JSON.
package main

import (
	"context"
	"crypto"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"iter"
	"log"
	"net"
	"net/http"
	"os"
	"strings"
	"time"

	"github.com/a2aproject/a2a-go/v2/a2a"
	"github.com/a2aproject/a2a-go/v2/a2aclient"
	"github.com/a2aproject/a2a-go/v2/a2aclient/agentcard"
	"github.com/a2aproject/a2a-go/v2/a2acompat/a2av0"
	"github.com/a2aproject/a2a-go/v2/a2acrypto"
	"github.com/a2aproject/a2a-go/v2/a2asrv"
)

func main() {
	if len(os.Args) != 5 {
		log.Fatal("usage: interop agent|caller <port|card URL> <binding> <version>")
	}
	target, binding, version := os.Args[2], os.Args[3], os.Args[4]
	var err error
	if os.Args[1] == "agent" {
		err = agent(target, binding, version)
	} else {
		err = caller(target, binding, version)
	}
	if err != nil {
		log.Fatal(err)
	}
}

// ---- agent ----

func echo(_ context.Context, ec *a2asrv.ExecutorContext) iter.Seq2[a2a.Event, error] {
	return func(yield func(a2a.Event, error) bool) {
		if ec.StoredTask == nil && !yield(a2a.NewSubmittedTask(ec, ec.Message), nil) {
			return
		}
		if !yield(a2a.NewStatusUpdateEvent(ec, a2a.TaskStateWorking, nil), nil) {
			return
		}
		input := textOf(ec.Message.Parts)
		if strings.HasPrefix(input, "hold") {
			wait := a2a.NewMessageForTask(a2a.MessageRoleAgent, ec, a2a.NewTextPart("Waiting for more input."))
			yield(a2a.NewStatusUpdateEvent(ec, a2a.TaskStateInputRequired, wait), nil)
			return
		}
		if !yield(a2a.NewArtifactEvent(ec, a2a.NewTextPart("echo: "+input)), nil) {
			return
		}
		yield(a2a.NewStatusUpdateEvent(ec, a2a.TaskStateCompleted, nil), nil)
	}
}

func agent(port, binding, version string) error {
	card := &a2a.AgentCard{
		Name:        fmt.Sprintf("Go echo (%s %s)", binding, version),
		Description: "Interoperability test agent",
		Version:     "1.0.0",
		SupportedInterfaces: []*a2a.AgentInterface{{
			URL:             "http://127.0.0.1:" + port + "/",
			ProtocolBinding: a2a.TransportProtocol(binding),
			ProtocolVersion: a2a.ProtocolVersion(version),
		}},
		Capabilities:       a2a.AgentCapabilities{Streaming: true},
		DefaultInputModes:  []string{"text/plain"},
		DefaultOutputModes: []string{"text/plain"},
		Skills: []a2a.AgentSkill{
			{ID: "echo", Name: "Echo", Description: "Echo the text back", Tags: []string{"test"}},
		},
	}
	var producer a2asrv.AgentCardProducer = a2asrv.AgentCardProducerFn(
		func(context.Context) (*a2a.AgentCard, error) { return card, nil })
	if encoded := os.Getenv("INTEROP_CARD_KEY"); encoded != "" {
		signer, err := newSigner(encoded)
		if err != nil {
			return err
		}
		producer = a2asrv.NewSignedCardProducer(producer,
			func(context.Context) ([]*a2acrypto.Signer, error) { return []*a2acrypto.Signer{signer}, nil })
	}

	handler := a2asrv.NewHandler(a2asrv.AgentExecutorFunc(echo))
	mux := http.NewServeMux()
	switch {
	case version == "0.3":
		producer = a2av0.NewAgentCardProducer(producer)
		mux.Handle("/", a2av0.NewJSONRPCHandler(handler))
	case binding == "JSONRPC":
		mux.Handle("/", a2asrv.NewJSONRPCHandler(handler))
	default:
		mux.Handle("/", a2asrv.NewRESTHandler(handler))
	}
	mux.Handle(a2asrv.WellKnownAgentCardPath, a2asrv.NewAgentCardHandler(producer))
	listener, err := net.Listen("tcp", "127.0.0.1:"+port)
	if err != nil {
		return err
	}
	fmt.Println("ready")
	return http.Serve(listener, mux)
}

func newSigner(encoded string) (*a2acrypto.Signer, error) {
	der, err := base64.StdEncoding.DecodeString(encoded)
	if err != nil {
		return nil, err
	}
	key, err := x509.ParsePKCS8PrivateKey(der)
	if err != nil {
		return nil, err
	}
	private, ok := key.(crypto.Signer)
	if !ok {
		return nil, errors.New("not a signing key")
	}
	return a2acrypto.NewSigner(a2acrypto.SignerConfig{PrivateKey: private, KeyID: "interop"})
}

// ---- caller ----

type taskView struct {
	State string `json:"state"`
	Text  string `json:"text"`
}

type streamView struct {
	States []string `json:"states"`
	Text   string   `json:"text"`
}

type report struct {
	Offered     []string   `json:"offered"`
	Send        taskView   `json:"send"`
	Get         taskView   `json:"get"`
	Stream      streamView `json:"stream"`
	Hold        string     `json:"hold"`
	Resume      taskView   `json:"resume"`
	Cancel      string     `json:"cancel"`
	UnknownTask string     `json:"unknown_task"`
	Push        string     `json:"push"`
	List        []bool     `json:"list,omitempty"`
}

type withToken struct{}

func (withToken) RoundTrip(req *http.Request) (*http.Response, error) {
	req = req.Clone(req.Context())
	req.Header.Set("Authorization", "Bearer "+os.Getenv("INTEROP_TOKEN"))
	return http.DefaultTransport.RoundTrip(req)
}

func textOf(parts a2a.ContentParts) string {
	var out strings.Builder
	for _, p := range parts {
		out.WriteString(p.Text())
	}
	return out.String()
}

func stateName(s a2a.TaskState) string {
	return strings.ToLower(strings.TrimPrefix(string(s), "TASK_STATE_"))
}

func view(t *a2a.Task) taskView {
	v := taskView{State: stateName(t.Status.State)}
	for _, artifact := range t.Artifacts {
		v.Text += textOf(artifact.Parts)
	}
	return v
}

func message(text string, held *a2a.Task) *a2a.SendMessageRequest {
	msg := a2a.NewMessage(a2a.MessageRoleUser, a2a.NewTextPart(text))
	if held != nil {
		msg.TaskID, msg.ContextID = held.ID, held.ContextID
	}
	return &a2a.SendMessageRequest{Message: msg}
}

func failure(err error) string {
	switch {
	case err == nil:
		return "no error"
	case errors.Is(err, a2a.ErrTaskNotFound):
		return "TaskNotFound"
	case errors.Is(err, a2a.ErrPushNotificationNotSupported):
		return "PushNotificationNotSupported"
	default:
		return err.Error()
	}
}

func caller(cardURL, binding, version string) error {
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	httpClient := &http.Client{Transport: withToken{}}
	card, err := agentcard.NewResolver(httpClient).Resolve(ctx, cardURL)
	if err != nil {
		return fmt.Errorf("card: %w", err)
	}
	var out report
	var chosen []*a2a.AgentInterface
	for _, i := range card.SupportedInterfaces {
		out.Offered = append(out.Offered, fmt.Sprintf("%s %s", i.ProtocolBinding, i.ProtocolVersion))
		if binding == "auto" || (string(i.ProtocolBinding) == binding && string(i.ProtocolVersion) == version) {
			chosen = append(chosen, i)
		}
	}
	card.SupportedInterfaces = chosen
	client, err := a2aclient.NewFromCard(ctx, card,
		a2aclient.WithJSONRPCTransport(httpClient),
		a2aclient.WithRESTTransport(httpClient),
		a2av0.WithJSONRPCTransport(a2av0.JSONRPCTransportConfig{Client: httpClient}))
	if err != nil {
		return fmt.Errorf("client: %w", err)
	}
	send := func(text string, held *a2a.Task) (*a2a.Task, error) {
		result, err := client.SendMessage(ctx, message(text, held))
		if err != nil {
			return nil, fmt.Errorf("send %q: %w", text, err)
		}
		task, ok := result.(*a2a.Task)
		if !ok {
			return nil, fmt.Errorf("send %q: got %T", text, result)
		}
		return task, nil
	}

	sent, err := send("one", nil)
	if err != nil {
		return err
	}
	out.Send = view(sent)
	got, err := client.GetTask(ctx, &a2a.GetTaskRequest{ID: sent.ID})
	if err != nil {
		return fmt.Errorf("get: %w", err)
	}
	out.Get = view(got)

	for event, err := range client.SendStreamingMessage(ctx, message("two", nil)) {
		if err != nil {
			return fmt.Errorf("stream: %w", err)
		}
		switch e := event.(type) {
		case *a2a.Task:
			out.Stream.States = append(out.Stream.States, stateName(e.Status.State))
		case *a2a.TaskStatusUpdateEvent:
			out.Stream.States = append(out.Stream.States, stateName(e.Status.State))
		case *a2a.TaskArtifactUpdateEvent:
			out.Stream.Text += textOf(e.Artifact.Parts)
		}
	}

	held, err := send("hold a", nil)
	if err != nil {
		return err
	}
	out.Hold = view(held).State
	resumed, err := send("three", held)
	if err != nil {
		return err
	}
	out.Resume = view(resumed)
	second, err := send("hold b", nil)
	if err != nil {
		return err
	}
	canceled, err := client.CancelTask(ctx, &a2a.CancelTaskRequest{ID: second.ID})
	if err != nil {
		return fmt.Errorf("cancel: %w", err)
	}
	out.Cancel = view(canceled).State

	_, err = client.GetTask(ctx, &a2a.GetTaskRequest{ID: "no-such-task"})
	out.UnknownTask = failure(err)
	hook := message("x", nil)
	hook.Config = &a2a.SendMessageConfig{PushConfig: &a2a.PushConfig{URL: "https://example.invalid/hook"}}
	_, err = client.SendMessage(ctx, hook)
	out.Push = failure(err)
	if version != "0.3" {
		listed, err := client.ListTasks(ctx, &a2a.ListTasksRequest{ContextID: sent.ContextID})
		if err != nil {
			return fmt.Errorf("list: %w", err)
		}
		for _, t := range listed.Tasks {
			out.List = append(out.List, t.ID == sent.ID)
		}
	}
	return json.NewEncoder(os.Stdout).Encode(out)
}
