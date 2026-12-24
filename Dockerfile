FROM python:3.14-alpine
RUN apk add --no-cache ffmpeg
COPY app.py house-style.css /app/
RUN python3 /app/app.py --check && mkdir /data && chown 1000:1000 /data
USER 1000:1000
ENV HOST=0.0.0.0 PORT=8077 DATA=/data
EXPOSE 8077
CMD ["python3", "-u", "/app/app.py"]
