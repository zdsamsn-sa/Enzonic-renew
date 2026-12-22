      - name: 清理旧运行（仅保留最近5次）
        if: always()
        continue-on-error: true
        env:
          GH_TOKEN: ${{ github.token }}
        run: |
          echo "🧹 清理旧运行，仅保留最近 5 次..."
          OLD_IDS=$(gh run list \
            --workflow "${{ github.workflow }}" \
            --limit 100 \
            --json databaseId,createdAt \
            --jq 'sort_by(.createdAt) | reverse | .[].databaseId' \
            | grep -v "^${{ github.run_id }}$" \
            | tail -n +5)

          if [ -z "$OLD_IDS" ]; then
            echo "✅ 历史运行不超过 4 次，无需清理"
            exit 0
          fi

          echo "$OLD_IDS" | while read -r id; do
            if [ -n "$id" ]; then
              echo "🗑️ 删除旧运行 ID: $id"
              gh run delete "$id" || echo "⚠️ 删除 $id 失败"
            fi
          done
          echo "✅ 清理完成"
