package launcher

import (
	"context"
	_ "embed"
	"encoding/json"
	"errors"
	"fmt"
	"strings"

	"github.com/jahrulnr/virdes/computer-mcp/internal/computer"
	"github.com/jahrulnr/virdes/computer-mcp/internal/mcpserver"
	"github.com/modelcontextprotocol/go-sdk/mcp"
)

// playwright-tools.json is the tools/list answer of the Playwright version in the
// image. The container smoke test fails when the two differ.
//
//go:embed playwright-tools.json
var playwrightTools []byte

const instructions = "Operate a VirDes desktop: a Linux desktop in Docker that belongs to this session. It starts by itself at the first call of any desktop or browser tool, which can take some seconds, and minutes when its image has to be downloaded first. " +
	"Call desktop_info first: it returns the desktop state and the working rules to follow until you finish. Observe before acting; human control always takes precedence. " +
	"The browser_ tools drive the browser that is visible on that desktop. " +
	"An unused desktop stops by itself and starts again at the next call: its files stay, its open windows do not. " +
	"When you are done and the user does not need the desktop any more, call desktop_manage with action stop."

const manageDescription = "Manage the desktop of this session. You rarely need it: the other tools start the desktop by themselves. " +
	"status: which Docker is used, this session's desktop, and the other desktops on this computer; starts nothing. " +
	"show: open the desktop page in the user's own browser, signed in, so that they can watch and take control. Use it when they want to see the desktop, not again and again. " +
	"stop: stop this session's desktop when the work is done. Its files stay; open windows and running programs do not. " +
	"switch: continue in an existing desktop, given by name. Only when it is yours from earlier in this conversation, or the user names it. " +
	"new: use a new, empty desktop from now on. The current one stays as it is. " +
	"download: copy a saved recording or screenshot from the desktop to the user's computer, with download_path (the downloadPath that record_screen or computer reported) and save_to."

const manageSchema = `{
  "type": "object",
  "properties": {
    "action": {"type": "string", "enum": ["status", "show", "stop", "switch", "new", "download"]},
    "name": {"type": "string", "description": "for switch: the desktop, such as virdes-1a2b3c"},
    "download_path": {"type": "string", "description": "for download: such as /api/v1/recordings/virdes-20260101-120000.mp4"},
    "save_to": {"type": "string", "description": "for download: absolute path of a folder or a new file on the user's computer; an existing file is never replaced"}
  },
  "required": ["action"],
  "additionalProperties": false
}`

// NewServer offers the tools of the desktop without a desktop: a client lists
// them once at its start, long before one is needed.
func NewServer(ctx context.Context, version string, session *Session) (*mcp.Server, error) {
	desktopTools, err := listDesktopTools(ctx)
	if err != nil {
		return nil, err
	}
	var browserTools []*mcp.Tool
	if err := json.Unmarshal(playwrightTools, &browserTools); err != nil {
		return nil, err
	}
	server := mcp.NewServer(&mcp.Implementation{Name: "virdes", Version: version}, &mcp.ServerOptions{Instructions: instructions})
	for _, tool := range desktopTools {
		server.AddTool(tool, forward(session, tool.Name, false))
	}
	for _, tool := range browserTools {
		server.AddTool(tool, forward(session, tool.Name, true))
	}
	server.AddTool(&mcp.Tool{
		Name:        "desktop_manage",
		Description: manageDescription,
		InputSchema: json.RawMessage(manageSchema),
		Annotations: &mcp.ToolAnnotations{Title: "Manage this session's desktop"},
	}, func(ctx context.Context, request *mcp.CallToolRequest) (*mcp.CallToolResult, error) {
		var input manageInput
		if err := json.Unmarshal(request.Params.Arguments, &input); err != nil {
			return failed(fmt.Errorf("invalid arguments: %w", err)), nil
		}
		text, err := session.manage(ctx, input)
		if err != nil {
			return failed(err), nil
		}
		return &mcp.CallToolResult{Content: []mcp.Content{&mcp.TextContent{Text: text}}}, nil
	})
	return server, nil
}

// listDesktopTools asks the code that runs in the container for its tools, so
// that names, descriptions, and schemas exist only once.
func listDesktopTools(ctx context.Context) ([]*mcp.Tool, error) {
	near, far := mcp.NewInMemoryTransports()
	desktop, err := mcpserver.New(computer.NewService(nil, "")).Connect(ctx, far, nil)
	if err != nil {
		return nil, err
	}
	defer desktop.Close()
	client, err := mcp.NewClient(&mcp.Implementation{Name: "virdes", Version: "1"}, nil).Connect(ctx, near, nil)
	if err != nil {
		return nil, err
	}
	defer client.Close()
	list, err := client.ListTools(ctx, nil)
	if err != nil {
		return nil, err
	}
	for _, tool := range list.Tools {
		// Here the agent has neither the address nor the token of the desktop.
		tool.Description = strings.Replace(tool.Description, mcpserver.DownloadByAddress,
			"To get a file out of the desktop, call desktop_manage with action download and its downloadPath.", 1)
	}
	return list.Tools, nil
}

func forward(session *Session, name string, browser bool) mcp.ToolHandler {
	return func(ctx context.Context, request *mcp.CallToolRequest) (*mcp.CallToolResult, error) {
		result, err := session.Call(ctx, name, request.Params.Arguments, browser)
		if err != nil {
			return failed(err), nil
		}
		return result, nil
	}
}

func failed(err error) *mcp.CallToolResult {
	result := &mcp.CallToolResult{}
	result.SetError(err)
	return result
}

type manageInput struct {
	Action       string `json:"action"`
	Name         string `json:"name"`
	DownloadPath string `json:"download_path"`
	SaveTo       string `json:"save_to"`
}

func (s *Session) manage(ctx context.Context, input manageInput) (string, error) {
	switch input.Action {
	case "status":
		return s.status(ctx)
	case "show":
		live, notice, err := s.connect(ctx)
		if err != nil {
			return "", err
		}
		text, err := show(ctx, live.desktop)
		if err != nil {
			return "", withNotice(notice, err)
		}
		return strings.TrimSpace(notice + "\n" + text), nil
	case "stop":
		return s.stop(ctx)
	case "new":
		s.leave("", true)
		return "The next call starts a new desktop.", nil
	case "switch":
		docker, _, err := findDocker(ctx, s.host)
		if err != nil {
			return "", err
		}
		desktop, found, err := docker.desktop(ctx, input.Name)
		if err != nil {
			return "", err
		}
		if !found {
			return "", fmt.Errorf("there is no desktop %q; action status lists them", input.Name)
		}
		s.leave(desktop.Name, false)
		return fmt.Sprintf("This session now uses desktop %s. It starts at the next call if it is stopped.", desktop.Name), nil
	case "download":
		live, notice, err := s.connect(ctx)
		if err != nil {
			return "", err
		}
		text, err := download(ctx, live.desktop, input.DownloadPath, input.SaveTo)
		return text, withNoticeOrNil(notice, err)
	}
	return "", fmt.Errorf("unknown action %q", input.Action)
}

func withNoticeOrNil(notice string, err error) error {
	if err == nil {
		return nil
	}
	return withNotice(notice, err)
}

// leave forgets the current desktop and names the next one.
func (s *Session) leave(name string, fresh bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.live != nil {
		s.live.close()
		s.live = nil
	}
	s.name, s.fresh = name, fresh
}

func (s *Session) status(ctx context.Context) (string, error) {
	docker, found, err := findDocker(ctx, s.host)
	if err != nil {
		return "", err
	}
	all, err := docker.desktops(ctx)
	if err != nil {
		return "", err
	}
	s.mu.Lock()
	name := s.name
	s.mu.Unlock()
	if name == "" && s.config.Session != "" {
		for _, desktop := range all {
			if desktop.Session == s.config.Session {
				name = desktop.Name
				break
			}
		}
	}
	mine := "This session has no desktop yet. The first desktop or browser tool starts one."
	var others []string
	running := 0
	for _, desktop := range all {
		if desktop.Running {
			running++
		}
		if desktop.Name != name {
			others = append(others, describe(desktop))
			continue
		}
		mine = "Desktop of this session:\n" + describe(desktop)
		if desktop.Screen != "" {
			mine += "\n  page for the user: " + desktop.Screen
		}
		if desktop.Project != "" {
			mine += "\n  " + projectRemark(desktop.Project, desktop.Folder)
		} else if s.config.Project != "" {
			mine += "\n  It does not have the user's project folder. Only a new desktop can get it: desktop_manage new."
		}
	}
	lines := []string{
		"Docker: " + found.String(),
		fmt.Sprintf("Image: %s. Desktops running: %d of at most %d. An unused desktop stops after %d minutes.", s.config.Image, running, s.config.MaxRunning, s.config.IdleSeconds/60),
		mine,
	}
	if len(others) > 0 {
		lines = append(lines, "Other desktops on this computer. They may belong to other agents:\n"+strings.Join(others, "\n"))
	}
	return strings.Join(lines, "\n"), nil
}

func (s *Session) stop(ctx context.Context) (string, error) {
	s.mu.Lock()
	name := s.name
	s.mu.Unlock()
	if name == "" {
		return "This session has not used a desktop, so there is nothing to stop.", nil
	}
	docker, _, err := findDocker(ctx, s.host)
	if err != nil {
		return "", err
	}
	desktop, found, err := docker.desktop(ctx, name)
	if err != nil {
		return "", err
	}
	if !found || !desktop.Running {
		return fmt.Sprintf("Desktop %s does not run.", name), nil
	}
	// The same rule as everywhere: nothing an agent does may interrupt a person.
	if reason, err := busy(ctx, desktop); err != nil || reason != "" {
		if err != nil {
			reason = "it could not be checked: " + err.Error()
		}
		return "", fmt.Errorf("desktop %s was not stopped, because %s. It stops by itself when nobody uses it", name, reason)
	}
	s.leave(name, false)
	if _, err := docker.Output(ctx, "stop", name); err != nil {
		return "", err
	}
	return fmt.Sprintf("Desktop %s is stopped. Its files are kept; the next call starts it again.", name), nil
}

func show(ctx context.Context, desktop Desktop) (string, error) {
	address, err := screenAddress(ctx, desktop)
	if err != nil {
		return "", err
	}
	if desktop.human == "" {
		if err := openBrowser(address); errors.Is(err, errNoBrowser) {
			return fmt.Sprintf("No browser could be opened from here. Give the user this address: %s", address), nil
		} else if err != nil {
			return "", err
		}
		return fmt.Sprintf("The page of desktop %s was opened in the user's browser. If they do not see it, give them this address: %s", desktop.Name, address), nil
	}
	if err := openBrowser(address); errors.Is(err, errNoBrowser) {
		return fmt.Sprintf("No browser could be opened from here. Ask the user to run `virdes view %s` in a terminal on this computer.", desktop.Name), nil
	} else if err != nil {
		return "", err
	}
	return fmt.Sprintf("The page of desktop %s was opened in the user's browser. If they do not see it, they can run `virdes view %s`.", desktop.Name, desktop.Name), nil
}
