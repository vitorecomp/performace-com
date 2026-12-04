const std = @import("std");
const builtin = @import("builtin");

const zzz = @import("zzz");
const http = zzz.http;
const Secsock = zzz.Secsock;
const tardy = zzz.tardy;
const Route = http.Router.Route;

// Explicit epoll backend: both Docker and Podman default seccomp profiles block
// io_uring_setup (causing Tardy(.auto) to fail with error.SystemOutdated), and
// epoll matches Actix Web / Tokio's mio epoll backend on Linux.
const Tardy = tardy.Tardy(.epoll);

pub const std_options: std.Options = .{ .log_level = .err };

const JsonPayload = struct {
    message: []const u8,
    status: []const u8,
    code: u16,
};

fn hello(ctx: *const http.Context, _: void) !http.Respond {
    return ctx.response.apply(.{
        .status = .OK,
        .mime = http.Mime.TEXT,
        .body = "Hello, world!",
    });
}

fn json(ctx: *const http.Context, _: void) !http.Respond {
    const payload: JsonPayload = .{
        .message = "Hello, world!",
        .status = "ok",
        .code = 200,
    };
    const body = try std.json.Stringify.valueAlloc(ctx.arena, payload, .{});
    return ctx.response.apply(.{
        .status = .OK,
        .mime = http.Mime.JSON,
        .body = body,
    });
}

fn parseWorkers(init: std.process.Init) !usize {
    const raw = init.environ_map.get("WORKERS") orelse return 4;
    const trimmed = std.mem.trim(u8, raw, " \t\r\n");
    const count = try std.fmt.parseUnsigned(usize, trimmed, 10);
    if (count == 0) return error.InvalidWorkers;
    return count;
}

pub fn main(init: std.process.Init) !void {
    const host: []const u8 = "0.0.0.0";
    const port: u16 = 8080;
    const workers = try parseWorkers(init);

    const allocator = switch (builtin.mode) {
        .debug, .safe => init.gpa,
        .fast, .small => std.heap.smp_allocator,
    };

    const transport: Secsock.Unsecured = .empty;
    // Create one SO_REUSEPORT listening socket per worker thread so the Linux kernel
    // distributes incoming connections evenly across workers without cross-epoll contention.
    const sockets = try allocator.alloc(Secsock, workers);
    defer allocator.free(sockets);

    var opened: usize = 0;
    errdefer for (sockets[0..opened]) |*s| s.deinit(allocator);
    for (sockets) |*s| {
        s.* = try transport.tcp(allocator, .{
            .host = host,
            .port = port,
            .backlog = 16384,
        });
        opened += 1;
    }
    defer for (sockets) |*s| s.deinit(allocator);

    var router: http.Router = try .init(allocator, &.{
        Route.init("/hello").get({}, hello).layer(),
        Route.init("/json").get({}, json).layer(),
    }, .{});
    defer router.deinit(allocator);

    // Static pooling avoids reallocating active Provision/Task slices across coroutine yields.
    // At WORKERS=4 this gives 8192 connections/worker (32768 total, 2.73x the 12000-client ramp).
    const max_conns_per_worker: u32 = @max(
        @as(u32, 8192),
        @as(u32, @intCast((32768 + workers - 1) / workers)),
    );

    const EntryParams = struct {
        router: *const http.Router,
        sockets: []const Secsock,
        max_conns: u32,
    };
    const params: EntryParams = .{
        .router = &router,
        .sockets = sockets,
        .max_conns = max_conns_per_worker,
    };

    const threading: tardy.Threading = if (workers == 1)
        .single
    else
        .{ .multi = workers };

    var t: Tardy = try .init(allocator, init.io, .{
        .threading = threading,
        .pooling = .static,
        .size_tasks_initial = @as(usize, max_conns_per_worker) + 64,
    });
    defer t.deinit();

    try t.entry(
        params,
        struct {
            fn entry(rt: *tardy.Runtime, p: EntryParams) !void {
                var server: http.Server = .init(.{
                    .stack_size = .@"64KiB",
                    .socket_buffer_size = .@"2KiB",
                    .max_keepalive_count = null,
                    .max_connection_count = p.max_conns,
                });
                defer server.deinit();

                try server.serve(rt, p.router, &p.sockets[rt.id]);
            }
        }.entry,
    );
}
