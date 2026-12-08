from tornado.web import RequestHandler


class LivenessHandler(RequestHandler):
    async def get(self):
        self.set_status(200)
        self.set_header("Content-Type", "application/json")
        self.write({"status": "ok"})


class ReadinessHandler(RequestHandler):
    async def get(self):
        self.set_header("Content-Type", "application/json")
        db_mgr = getattr(self.application, "db_mgr", None)
        if db_mgr is None:
            self.set_status(503)
            self.write({"status": "unavailable", "reason": "database_not_configured"})
            return

        try:
            await db_mgr.ping()
            self.set_status(200)
            self.write({"status": "ready"})
        except Exception as e:
            self.set_status(503)
            self.write({"status": "unavailable", "reason": str(e)})
